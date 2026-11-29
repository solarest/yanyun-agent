import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.agent_loop.session_management import SessionManagementUseCase
from src.application.services.session_title_generator import SessionTitleGenerator
from src.domain.session import Session, SessionStatus
from src.infrastructure.database import Base
from src.infrastructure.repositories.sqlite_session_message_repo import SQLiteSessionMessageRepository
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'session.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as db:
            await SQLiteSessionRepository(db).add(Session(id="chat", agent_id="agent"))
        yield factory
    finally:
        await engine.dispose()


def simultaneous_readers(size):
    """Let callers that read a snapshot before writing all see the same row."""
    barrier = asyncio.Barrier(size)

    class Readers(SQLiteSessionRepository):
        async def get_by_id(self, session_id):
            session = await super().get_by_id(session_id)
            await asyncio.wait_for(barrier.wait(), 3)
            return session

    return Readers


async def test_concurrent_sends_count_both_messages_and_schedule_one_title(sessions):
    repo_type = simultaneous_readers(2)
    generated = SimpleNamespace(generate=AsyncMock())

    async def send(content):
        async with sessions() as db:
            sender = SendMessageUseCase(repo_type(db), SQLiteSessionMessageRepository(db), None,
                                        title_generator=generated)
            return (await sender.execute("agent", "chat", content))["user_message"]

    messages = await asyncio.gather(send("first"), send("second"))
    await asyncio.sleep(0)
    async with sessions() as db:
        row = await SQLiteSessionRepository(db).get_by_id("chat")
        assert row.message_count == 2
        assert row.last_message_preview == max(messages, key=lambda m: m.created_at).content
        assert len(await SQLiteSessionMessageRepository(db).list_by_session("chat")) == 2
    generated.generate.assert_awaited_once()


@pytest.mark.parametrize("action", ["archive", "generated", "fallback"])
async def test_explicit_title_archive_and_message_survive_a_delayed_writer(sessions, action):
    snapshot, release = asyncio.Event(), asyncio.Event()

    class DelayedRead(SQLiteSessionRepository):
        async def get_by_id(self, session_id):
            row = await super().get_by_id(session_id)
            snapshot.set()
            await release.wait()
            return row

    async def delayed_write():
        async with sessions() as db:
            repo = DelayedRead(db)
            if action == "archive":
                return await SessionManagementUseCase(repo, SQLiteSessionMessageRepository(db)).update_session(
                    "chat", status="archived",
                )
            model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content="Automatic")))
            if action == "fallback":
                model.ainvoke.side_effect = RuntimeError("Local model unavailable")
            await SessionTitleGenerator(SimpleNamespace(create_chat_model=lambda: model), repo).generate(
                "chat", "First message",
            )

    writer = asyncio.create_task(delayed_write())
    read = asyncio.create_task(snapshot.wait())
    try:
        # An atomic writer can finish without reading. A snapshot-based writer
        # resumes after the other requests have committed their changes.
        await asyncio.wait({writer, read}, return_when=asyncio.FIRST_COMPLETED, timeout=3)
        async with sessions() as db:
            repo, messages = SQLiteSessionRepository(db), SQLiteSessionMessageRepository(db)
            await SessionManagementUseCase(repo, messages).update_session(
                "chat", title="Chosen", status="archived" if action != "archive" else None,
            )
            await SendMessageUseCase(repo, messages, None).execute("agent", "chat", "Newer message")
    finally:
        release.set()
        read.cancel()
        await asyncio.gather(read, return_exceptions=True)
        await writer
    async with sessions() as db:
        row = await SQLiteSessionRepository(db).get_by_id("chat")
        assert (row.title, row.status, row.message_count, row.last_message_preview) == (
            "Chosen", SessionStatus.ARCHIVED, 1, "Newer message",
        )


@pytest.mark.parametrize("delayed_is_older", [True, False])
async def test_late_message_uses_message_time_even_if_the_session_was_renamed(sessions, delayed_is_older):
    saved, release = asyncio.Event(), asyncio.Event()

    class DelayedMessages(SQLiteSessionMessageRepository):
        async def add(self, message):
            result = await super().add(message)
            saved.set()
            await release.wait()
            return result

    async with sessions() as slow, sessions() as fast:
        immediate = SendMessageUseCase(SQLiteSessionRepository(fast), SQLiteSessionMessageRepository(fast), None)
        delayed = SendMessageUseCase(SQLiteSessionRepository(slow), DelayedMessages(slow), None)
        if not delayed_is_older:
            await immediate.execute("agent", "chat", "Earlier note")
        text = "Earlier note" if delayed_is_older else "Latest note"
        task = asyncio.create_task(delayed.execute("agent", "chat", text))
        try:
            await asyncio.wait_for(saved.wait(), 3)
            if delayed_is_older:
                await immediate.execute("agent", "chat", "Latest note")
            edit = await SessionManagementUseCase(immediate.session_repo, immediate.message_repo).update_session(
                "chat", title="Chosen", status="archived",
            )
        finally:
            release.set()
            await task
    async with sessions() as db:
        row = await SQLiteSessionRepository(db).get_by_id("chat")
        assert row.message_count == 2
        assert row.last_message_preview == "Latest note"
        assert row.title == "Chosen" and row.status == SessionStatus.ARCHIVED
        assert row.updated_at >= edit.updated_at


async def test_background_title_can_finish_after_the_request_session_closes(sessions):
    from sqlalchemy.ext.asyncio import AsyncSession

    started, release = asyncio.Event(), asyncio.Event()

    class RequestSession(AsyncSession):
        closed_by_request = False

        async def execute(self, *args, **kwargs):
            assert not self.closed_by_request, "request session already closed"
            return await super().execute(*args, **kwargs)

    async def generate(prompt):
        started.set()
        await release.wait()
        return SimpleNamespace(content="Local title")

    async with sessions() as owner:
        request_db = RequestSession(bind=owner.bind)
        model = SimpleNamespace(ainvoke=generate)
        title = SessionTitleGenerator(SimpleNamespace(create_chat_model=lambda: model), SQLiteSessionRepository(request_db))
        job = asyncio.create_task(title.generate("chat", "first note"))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await request_db.close()
            request_db.closed_by_request = True
        finally:
            release.set()
            await job
    async with sessions() as db:
        assert (await SQLiteSessionRepository(db).get_by_id("chat")).title == "Local title"


@pytest.mark.parametrize("with_history", [False, True], ids=["preview-only", "archived-after-message"])
async def test_existing_sqlite_session_keeps_its_preview_through_migration_and_replay(
    tmp_path, monkeypatch, with_history,
):
    from datetime import datetime, timedelta

    from sqlalchemy import create_engine, text
    from src.infrastructure.database import session as database
    from src.infrastructure.database.models.agent_model import SessionMessageModel

    path = tmp_path / "older.db"
    engine = create_engine(f"sqlite:///{path}")
    monkeypatch.setattr(database, "sync_engine", engine)
    at = datetime(2023, 4, 5, 12)
    try:
        with engine.begin() as db:
            db.execute(text("""CREATE TABLE sessions (
                id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
                message_count INTEGER NOT NULL, last_message_preview TEXT NOT NULL,
                created_at DATETIME NOT NULL, updated_at DATETIME)"""))
            db.execute(text("""INSERT INTO sessions VALUES
                ('chat', 'agent', 'Existing', 'archived', 2, 'Before upgrade', :t, :edit)"""), {"t": at, "edit": at + timedelta(hours=1) if with_history else at})
            if with_history:
                SessionMessageModel.__table__.create(db)
                db.execute(SessionMessageModel.__table__.insert(), [
                    {"id": "user", "session_id": "chat", "role": "user", "content": "Start",
                     "created_at": at - timedelta(minutes=1)},
                    {"id": "assistant", "session_id": "chat", "role": "assistant", "content": "Before upgrade",
                     "created_at": at},
                ])
        database.init_db()
        database.init_db()
    finally:
        engine.dispose()

    async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with async_sessionmaker(async_engine)() as db:
            repo = SQLiteSessionRepository(db)
            edit = await repo.update_details("chat", status=SessionStatus.ARCHIVED)
            older = await repo.record_message("chat", "Old replay", message_time=at - timedelta(seconds=1))
            assert (older.message_count, older.last_message_preview) == (3, "Before upgrade")
            assert older.updated_at == edit.updated_at
            latest = await repo.record_message("chat", "x" * 110, message_time=at + timedelta(seconds=1))
            assert (latest.message_count, latest.last_message_preview) == (4, "x" * 100)
            assert latest.updated_at == edit.updated_at
    finally:
        await async_engine.dispose()


async def test_message_metadata_obeys_outer_sqlite_transaction(sessions):
    from sqlalchemy.ext.asyncio import AsyncSession

    async with sessions() as original, original.bind.connect() as conn:
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
        async with AsyncSession(conn, join_transaction_mode="create_savepoint") as db:
            saved = await SQLiteSessionRepository(db).record_message("chat", "Provisional")
            assert saved.message_count == 1
        await conn.rollback()
    async with sessions() as reader:
        row = await SQLiteSessionRepository(reader).get_by_id("chat")
        assert (row.message_count, row.last_message_preview) == (0, "")


async def test_original_five_method_session_port_can_be_injected_into_message_services(sessions):
    from src.application.services.task_completion_service import TaskCompletionService
    from src.domain.repositories.session_repository import ISessionRepository as LegacyPort
    from src.domain.session import ISessionRepository
    from src.domain.task import Task, TaskStatus

    assert LegacyPort is ISessionRepository

    class FiveMethodSessions(LegacyPort):
        def __init__(self, store):
            self.store = store

        async def get_by_id(self, session_id):
            return await self.store.get_by_id(session_id)

        async def add(self, session):
            return await self.store.add(session)

        async def update(self, session):
            return await self.store.update(session)

        async def remove(self, session_id):
            return await self.store.remove(session_id)

        async def list_by_agent(self, agent_id, limit=50, offset=0):
            return await self.store.list_by_agent(agent_id, limit, offset)

    async with sessions() as db:
        port = FiveMethodSessions(SQLiteSessionRepository(db))
        messages = SQLiteSessionMessageRepository(db)
        await SendMessageUseCase(port, messages, None).execute("agent", "chat", "Question")
        await TaskCompletionService(messages, session_repo=port).finalize(
            task=Task(id="reply", session_id="chat", status=TaskStatus.RUNNING),
            session_id="chat", result={"final_result": "Answer"},
        )
        row = await port.get_by_id("chat")
        assert (row.message_count, row.last_message_preview) == (2, "Answer")
        assert await port.set_generated_title("chat", "Automatic")
        await port.update_details("chat", title="Chosen", status=SessionStatus.ARCHIVED)
        assert not await port.set_generated_title("chat", "Late title")
        row = await port.get_by_id("chat")
        assert (row.title, row.status, row.message_count) == ("Chosen", SessionStatus.ARCHIVED, 2)
        assert await port.record_message("missing", "Question") is None
        assert await port.update_details("missing", title="Chosen") is None
        assert not await port.set_generated_title("missing", "Automatic")


@pytest.mark.parametrize("layout", ["single-turn", "completed-history", "deferred-same-preview"])
async def test_upgrade_recovers_a_saved_reply_after_an_edit(tmp_path, monkeypatch, layout):
    from dataclasses import replace
    from sqlalchemy import create_engine
    from src.application.services.session_file_storage import SessionFileStorage
    from src.application.services.task_completion_service import TaskCompletionService
    from src.domain.session import SessionMessage, SessionMessageRole
    from src.infrastructure.database import session as database
    from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository

    path = tmp_path / "upgrade.db"
    engine = create_engine(f"sqlite:///{path}")
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(database, "sync_engine", engine)
    storage = SessionFileStorage(str(tmp_path / "sessions"))
    database.init_db()

    async def save_unfinished_turn(sent, reply, messages):
        # Older workers could commit the pair before updating the task and its session.
        task_id = sent["task_id"]
        await messages.save_turn(
            replace(sent["user_message"], task_id=task_id),
            SessionMessage(session_id="chat", task_id=task_id, role=SessionMessageRole.ASSISTANT, content=reply),
        )

    try:
        async with factory() as db:
            chats = SQLiteSessionRepository(db)
            messages = SQLiteSessionMessageRepository(db)
            tasks = SQLiteTaskRepository(db)
            sender = SendMessageUseCase(chats, messages, tasks, file_storage=storage)
            await chats.add(Session(id="chat", agent_id="agent"))
            if layout != "single-turn":
                first = await sender.execute("agent", "chat", "Previous question")
                if layout == "completed-history":
                    await TaskCompletionService(messages, tasks, chats, file_storage=storage).finalize(
                        task=await tasks.get_by_id(first["task_id"]), session_id="chat",
                        task_dir=storage.base_path / "chat" / first["task_id"], result={"final_result": "Earlier reply"},
                    )
                else:
                    await save_unfinished_turn(first, "Earlier reply", messages)
            sent = await sender.execute("agent", "chat", "Question")
            await save_unfinished_turn(sent, "Recorded answer", messages)
            if layout == "deferred-same-preview":
                await sender.execute("agent", "chat", "Question")
            before = await SessionManagementUseCase(chats, messages).update_session("chat", title="Chosen", status="archived")

        # Remove the new field so startup reads exactly the pre-upgrade session schema.
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE sessions DROP COLUMN last_message_at")
        database.init_db()
        database.init_db()
        async with factory() as db:
            chats = SQLiteSessionRepository(db)
            messages = SQLiteSessionMessageRepository(db)
            tasks = SQLiteTaskRepository(db)
            task = await tasks.get_by_id(sent["task_id"])
            completion = TaskCompletionService(messages, tasks, chats, file_storage=storage)
            for _ in range(2):
                await completion.finalize(
                    task=task, session_id="chat", task_dir=storage.base_path / "chat" / task.id,
                    result={"final_result": "Retry"},
                )
            after = await chats.get_by_id("chat")
            history = await messages.list_by_session("chat")
            assert task.result == history[-1].content == "Recorded answer"
            expected_preview = "Question" if layout == "deferred-same-preview" else "Recorded answer"
            assert after.last_message_preview == expected_preview
            assert after.message_count == before.message_count + 1
            assert (after.title, after.status, after.updated_at) == (before.title, before.status, before.updated_at)
    finally:
        await async_engine.dispose()
        engine.dispose()
