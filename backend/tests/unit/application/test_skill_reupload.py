import asyncio
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.skills.management import SkillManagementUseCase
from src.application.skills.storage import SkillStorageService
from src.application.skills.upload import SkillUploadError, SkillUploadService
from src.domain.skills import SkillDef
from src.infrastructure.database.models.agent_model import SkillModel
from src.infrastructure.skills import SQLiteSkillRepository
from src.presentation.dependencies import get_skill_upload_service
from src.presentation.routes.skills import router


def package(markdown, asset="asset"):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", markdown)
        archive.writestr("assets/example.txt", asset)
    return buffer.getvalue()


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'skills.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SkillModel.__table__.create)
        yield (
            async_sessionmaker(engine, expire_on_commit=False),
            SkillStorageService(tmp_path / "packages"),
        )
    finally:
        await engine.dispose()


def directories(storage):
    return {item.name for item in storage.storage_root.iterdir()}


def assert_files(storage, skill, asset):
    directory = storage.get_skill_path(skill.file_path)
    assert (directory / "SKILL.md").read_text() == skill.content
    assert (directory / "assets/example.txt").read_text() == asset


@pytest.mark.parametrize(
    "invalid, message",
    [
        (b"invalid", "ZIP"),
        (package("missing title"), "有效的标题"),
        (package("# Taken"), "已存在"),
    ],
)
async def test_rejected_reupload_preserves_both_published_packages(store, invalid, message):
    sessions, storage = store
    async with sessions() as db:
        service = SkillUploadService(SQLiteSkillRepository(db), storage)
        original = await service.upload(package("# Original", "old"))
        other = await service.upload(package("# Taken", "other"))
        with pytest.raises(SkillUploadError, match=message):
            await service.reupload(original.id, invalid)
    async with sessions() as reader:
        assert await SQLiteSkillRepository(reader).get_by_id(original.id) == original
    assert directories(storage) == {original.file_path, other.file_path}
    assert_files(storage, original, "old")
    assert_files(storage, other, "other")


async def test_database_rejection_rolls_back_files_and_metadata(store):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        original = await service.upload(package("# Original", "old"))
        await db.execute(
            text(
                "CREATE TRIGGER deny_path BEFORE UPDATE OF file_path ON skills "
                "BEGIN SELECT RAISE(ABORT, 'rejected path'); END"
            )
        )
        await db.commit()
        with pytest.raises(IntegrityError, match="rejected path"):
            await service.reupload(original.id, package("# Rejected", "failed"))
    async with sessions() as reader:
        assert await SQLiteSkillRepository(reader).get_by_id(original.id) == original
    assert directories(storage) == {original.file_path}
    assert_files(storage, original, "old")


@pytest.mark.parametrize("old_path", ["", None, "missing-directory", "."])
async def test_legacy_paths_preserve_other_skill_files_and_http_response(store, old_path):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        neighbor = await service.upload(package("# Neighbor", "separate"))
        old = await repo.add(
            SkillDef(
                id="legacy",
                name="Legacy",
                description="",
                enabled=False,
                category="legacy",
                trigger_keywords=["old"],
            )
        )
        await db.execute(
            text("UPDATE skills SET file_path=:path WHERE id='legacy'"), {"path": old_path}
        )
        await db.commit()
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_skill_upload_service] = lambda: service
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            response = await client.put(
                "/api/skills/legacy/upload",
                files={
                    "file": (
                        "new.zip",
                        package("# Fresh\n\nNew description", "new"),
                        "application/zip",
                    )
                },
            )
        assert response.status_code == 200
        payload = response.json()
        latest = await repo.get_by_id(old.id)
        assert payload == {
            "id": old.id,
            "name": "Fresh",
            "description": "New description",
            "content": latest.content,
            "file_path": latest.file_path,
            "trigger_keywords": ["old"],
            "steps": [],
            "category": "legacy",
            "enabled": False,
            "created_at": old.created_at.isoformat(),
            "updated_at": latest.updated_at.isoformat(),
        }
        assert str(UUID(latest.file_path)) == latest.file_path
        assert directories(storage) == {neighbor.file_path, latest.file_path}
        assert_files(storage, latest, "new")
        assert_files(storage, neighbor, "separate")


async def test_overlapping_reuploads_retire_each_actual_previous_package(store, monkeypatch):
    sessions, storage = store
    async with sessions() as first_db, sessions() as second_db:
        first = SkillUploadService(SQLiteSkillRepository(first_db), storage)
        old = await first.upload(package("# Original", "old"))
        repo = SQLiteSkillRepository(second_db)
        second = SkillUploadService(repo, storage)
        get = repo.get_by_id
        read, resume = asyncio.Event(), asyncio.Event()

        async def pause_after_read(skill_id):
            snapshot = await get(skill_id)
            read.set()
            await resume.wait()
            return snapshot

        monkeypatch.setattr(repo, "get_by_id", pause_after_read)
        pending = asyncio.create_task(second.reupload(old.id, package("# Final", "second")))
        try:
            await asyncio.wait_for(read.wait(), 3)
            interim = await first.reupload(old.id, package("# Interim", "first"))
            assert_files(storage, interim, "first")
        finally:
            resume.set()
            final = await asyncio.wait_for(pending, 3)
    async with sessions() as reader:
        assert await SQLiteSkillRepository(reader).get_by_id(old.id) == final
    assert directories(storage) == {final.file_path}
    assert_files(storage, final, "second")


async def test_stale_toggle_cannot_restore_an_already_retired_package(store, monkeypatch):
    sessions, storage = store
    async with sessions() as first_db, sessions() as second_db:
        service = SkillUploadService(SQLiteSkillRepository(first_db), storage)
        old = await service.upload(package("# Original", "old"))
        repo = SQLiteSkillRepository(second_db)
        stale = await repo.get_by_id(old.id)
        latest = await service.reupload(old.id, package("# Latest", "new"))
        monkeypatch.setattr(repo, "get_by_id", AsyncMock(return_value=stale))
        toggled = await SkillManagementUseCase(repo).toggle_enabled(old.id)
        assert not toggled.enabled
        assert toggled.file_path == latest.file_path
    async with sessions() as reader:
        assert await SQLiteSkillRepository(reader).get_by_id(old.id) == toggled
    assert directories(storage) == {latest.file_path}
    assert_files(storage, toggled, "new")


async def test_delete_only_retires_the_package_it_commits(store, monkeypatch):
    sessions, storage = store
    async with sessions() as first_db, sessions() as second_db:
        first = SkillUploadService(SQLiteSkillRepository(first_db), storage)
        old = await first.upload(package("# Original", "old"))
        repo = SQLiteSkillRepository(second_db)
        stale = await repo.get_by_id(old.id)
        latest = await first.reupload(old.id, package("# Latest", "new"))
        await second_db.execute(
            text(
                "CREATE TRIGGER deny_delete BEFORE DELETE ON skills "
                "BEGIN SELECT RAISE(ABORT, 'preserve skill'); END"
            )
        )
        await second_db.commit()
        second = SkillUploadService(repo, storage)
        with pytest.raises(IntegrityError, match="preserve skill"):
            await second.delete_with_files(old.id)
        assert_files(storage, latest, "new")
        await second_db.rollback()
        await second_db.execute(text("DROP TRIGGER deny_delete"))
        await second_db.commit()
        monkeypatch.setattr(repo, "get_by_id", AsyncMock(return_value=stale))
        assert await second.delete_with_files(old.id)
        assert not await second.delete_with_files(old.id)
    assert directories(storage) == set()


@pytest.mark.parametrize("alias", ["{}", "{}/", "./{}/."])
async def test_shared_legacy_package_is_retained_until_last_reference_leaves(store, alias):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        old = await service.upload(package("# Original", "shared"))
        await repo.add(
            SkillDef(
                id="alias",
                name="Other",
                description="",
                content=old.content,
                file_path=alias.format(old.file_path),
            )
        )
        latest = await service.reupload(old.id, package("# Latest", "new"))
        assert_files(storage, old, "shared")
        assert_files(storage, latest, "new")
        assert await service.delete_with_files("alias")
        assert directories(storage) == {latest.file_path}


@pytest.mark.parametrize("replace", [False, True], ids=["create", "replace"])
@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
async def test_cancelled_upload_retains_only_committed_files(store, monkeypatch, replace, committed):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        old = await service.upload(package("# Old", "old")) if replace else None
        commit = db.commit
        reached = asyncio.Event()

        async def interrupt_commit():
            if committed:
                await commit()
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(db, "commit", interrupt_commit)
        new_package = package("# New", "new")
        operation = service.reupload(old.id, new_package) if replace else service.upload(new_package)
        pending = asyncio.create_task(operation)
        await asyncio.wait_for(reached.wait(), 3)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    async with sessions() as reader:
        published, _ = await SQLiteSkillRepository(reader).list_all()
    assert directories(storage) == {skill.file_path for skill in published}
    expected_names = ["Old"] if old else []
    if committed:
        expected_names = ["New"]
    assert [skill.name for skill in published] == expected_names
    for skill in published:
        assert_files(storage, skill, "new" if committed else "old")


async def test_create_database_rejection_retires_only_staged_package(store):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        old = await service.upload(package("# Original", "old"))
        await db.execute(text(
            "CREATE TRIGGER reject_create BEFORE INSERT ON skills "
            "BEGIN SELECT RAISE(ABORT, 'unavailable'); END"
        ))
        await db.commit()
        with pytest.raises(IntegrityError, match="unavailable"):
            await service.upload(package("# New", "new"))
        assert await repo.get_by_id(old.id) == old
    assert directories(storage) == {old.file_path}
    assert_files(storage, old, "old")


async def test_cancelled_replacement_retires_the_committed_predecessor(store, monkeypatch):
    sessions, storage = store
    async with sessions() as first_db, sessions() as second_db:
        first = SkillUploadService(SQLiteSkillRepository(first_db), storage)
        old = await first.upload(package("# Old", "old"))
        second_repo = SQLiteSkillRepository(second_db)
        second = SkillUploadService(second_repo, storage)
        stale = await second_repo.get_by_id(old.id)
        await first.reupload(old.id, package("# Middle", "middle"))
        monkeypatch.setattr(second_repo, "get_by_id", AsyncMock(return_value=stale))
        commit = second_db.commit

        async def cancel_after_commit():
            await commit()
            raise asyncio.CancelledError

        monkeypatch.setattr(second_db, "commit", cancel_after_commit)
        with pytest.raises(asyncio.CancelledError):
            await second.reupload(old.id, package("# Current", "new"))

    async with sessions() as reader:
        current = await SQLiteSkillRepository(reader).get_by_id(old.id)
    assert current.name == "Current"
    assert directories(storage) == {current.file_path}
    assert_files(storage, current, "new")


@pytest.mark.parametrize("committed", [False, True])
async def test_cancelled_delete_retires_only_a_committed_deletion(store, monkeypatch, committed):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        old = await service.upload(package("# Old", "old"))
        commit = db.commit

        async def interrupted_commit():
            if committed:
                await commit()
            raise asyncio.CancelledError

        monkeypatch.setattr(db, "commit", interrupted_commit)
        with pytest.raises(asyncio.CancelledError):
            await service.delete_with_files(old.id)
    async with sessions() as reader:
        current = await SQLiteSkillRepository(reader).get_by_id(old.id)
    assert directories(storage) == (set() if committed else {old.file_path})
    if committed:
        assert current is None
    else:
        assert current == old
        assert_files(storage, current, "old")


async def test_concurrent_duplicate_names_preserve_the_losing_skill(store):
    sessions, storage = store
    async with sessions() as db_a, sessions() as db_b:
        first = SkillUploadService(SQLiteSkillRepository(db_a), storage)
        second = SkillUploadService(SQLiteSkillRepository(db_b), storage)
        originals = [
            await first.upload(package("# First", "old-a")),
            await second.upload(package("# Second", "old-b")),
        ]
        results = await asyncio.gather(
            first.reupload(originals[0].id, package("# Shared", "new-a")),
            second.reupload(originals[1].id, package("# Shared", "new-b")),
            return_exceptions=True,
        )
    async with sessions() as reader:
        saved = [await SQLiteSkillRepository(reader).get_by_id(skill.id) for skill in originals]
    assert sum(isinstance(result, SkillUploadError) for result in results) == 1
    for i, result in enumerate(results):
        if isinstance(result, SkillUploadError):
            assert "已存在" in str(result)
            assert saved[i] == originals[i]
            assert_files(storage, saved[i], ("old-a", "old-b")[i])
        else:
            assert saved[i] == result
            assert saved[i].name == "Shared"
            assert_files(storage, saved[i], ("new-a", "new-b")[i])
    assert directories(storage) == {skill.file_path for skill in saved}


async def test_staging_cannot_overwrite_preexisting_directory(store, monkeypatch):
    sessions, storage = store
    async with sessions() as db:
        repo = SQLiteSkillRepository(db)
        service = SkillUploadService(repo, storage)
        original = await service.upload(package("# Original", "old"))
        monkeypatch.setattr(
            "src.application.skills.storage.uuid4", lambda: UUID(original.file_path)
        )
        with pytest.raises(SkillUploadError):
            await service.reupload(original.id, package("# Rejected", "failed"))
        assert await repo.get_by_id(original.id) == original
        assert_files(storage, original, "old")
        assert directories(storage) == {original.file_path}
