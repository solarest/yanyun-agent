"""Bind the message runtime's repository ports to one SQLite session."""

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from src.application.message_repositories import MessageRepositories
from src.infrastructure.agent import SQLiteAgentRepository
from src.infrastructure.database.session import AsyncSessionLocal
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.infrastructure.skills import SQLiteSkillRepository


def sqlite_message_repositories(db: AsyncSession) -> MessageRepositories:
    return MessageRepositories(
        agents=SQLiteAgentRepository(db),
        sessions=SQLiteSessionRepository(db),
        messages=SQLiteSessionMessageRepository(db),
        tasks=SQLiteTaskRepository(db),
        skills=SQLiteSkillRepository(db),
    )


@asynccontextmanager
async def isolated_message_repositories(parent: SQLiteTaskRepository):
    bind = parent.session.bind
    if isinstance(bind, AsyncConnection):
        bind = bind.engine
    options = {"bind": bind} if bind is not None else {}
    async with AsyncSessionLocal(**options) as db:
        yield sqlite_message_repositories(db)
