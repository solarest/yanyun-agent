"""SQLite contracts for Agent persistence and the historical import path."""

from dataclasses import asdict
from datetime import datetime

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.domain.agent import Agent
from src.infrastructure.agent import SQLiteAgentRepository
from src.infrastructure.database.models.agent_model import AgentModel
from src.infrastructure.repositories.sqlite_agent_repo import (
    SQLiteAgentRepository as LegacySQLiteAgentRepository,
)
from src.presentation.dependencies import get_agent_repository

CONFIG_CONTENT = {
    "identity_md": "# IDENTITY\nOriginal identity",
    "soul_md": "# SOUL\nOriginal tone",
    "agents_md": "# AGENTS\nOriginal rules",
    "bootstrap_md": "# BOOTSTRAP\nOriginal setup",
    "memory_md": "# MEMORY\nOriginal notes",
    "tools_md": "# TOOLS\n- web_search",
    "user_md": "# USER\nOriginal preferences",
}


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agents.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(AgentModel.__table__.create)
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


def test_legacy_import_exposes_the_agent_repository():
    assert LegacySQLiteAgentRepository is SQLiteAgentRepository


async def test_agent_crud_and_pagination_across_sessions(sessions):
    older = Agent(name="Older", created_at=datetime(2025, 1, 1), **CONFIG_CONTENT)
    newer = Agent(name="Newer", created_at=datetime(2025, 1, 2))
    async with sessions() as db:
        repo = get_agent_repository(db)
        await repo.add(older)
        await repo.add(newer)

    async with sessions() as db:
        repo = get_agent_repository(db)
        assert [agent.id for agent in await repo.list_all()] == [newer.id, older.id]
        assert [agent.id for agent in await repo.list_all(limit=1, offset=1)] == [older.id]
        loaded = await repo.get_by_name("Older")
        assert asdict(loaded) == asdict(older)
        loaded.name = "Renamed"
        loaded.description = "Updated description"
        loaded.set_vibes(["calm", "concise"])
        loaded.update_config(**{key: value + " revised" for key, value in CONFIG_CONTENT.items()})
        await repo.update(loaded)

    async with sessions() as db:
        repo = get_agent_repository(db)
        assert asdict(await repo.get_by_id(older.id)) == asdict(loaded)
        assert await repo.get_by_name("Older") is None
        assert await repo.remove(older.id) is True

    async with sessions() as db:
        repo = get_agent_repository(db)
        assert await repo.get_by_id(older.id) is None
        assert await repo.get_by_name("Renamed") is None
        assert await repo.remove(older.id) is False
        assert await repo.update_config(older.id, {"user_md": "Missing"}) is None
        with pytest.raises(ValueError, match="not found"):
            await repo.update(loaded)


@pytest.mark.parametrize(
    ("stored_version", "version_on_read", "version_after_edit"),
    [(7, 7, 8), (0, 1, 1)],
)
async def test_partial_config_update_preserves_existing_rows(
    sessions,
    stored_version,
    version_on_read,
    version_after_edit,
):
    async with sessions.begin() as db:
        await db.execute(
            insert(AgentModel).values(
                id="legacy",
                name="Existing agent",
                vibes="",
                config_version=stored_version,
                **CONFIG_CONTENT,
            )
        )

    async with sessions() as db:
        repo = get_agent_repository(db)
        agent = await repo.get_by_id("legacy")
        assert {key: getattr(agent, key) for key in CONFIG_CONTENT} == CONFIG_CONTENT
        assert agent.get_vibes() == []
        assert agent.config_version == version_on_read
        updated = await repo.update_config(
            agent.id,
            {"tools_md": "New tools", "soul_md": "", "user_md": None, "name": "Ignored"},
        )
        assert updated.config_version == version_after_edit
        assert updated.updated_at is not None

    async with sessions() as db:
        persisted = await get_agent_repository(db).get_by_name("Existing agent")
        expected = {**CONFIG_CONTENT, "tools_md": "New tools", "soul_md": ""}
        assert {key: getattr(persisted, key) for key in expected} == expected
        assert persisted.config_version == version_after_edit
