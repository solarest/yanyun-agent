"""Bind the message runtime's repository ports to one SQLite session."""

from contextlib import asynccontextmanager
from functools import partial

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from src.application.message_repositories import MessageRepositories
from src.application.services.task_completion_service import TaskCompletionService
from src.infrastructure.agent import SQLiteAgentRepository
from src.infrastructure.database.session import AsyncSessionLocal
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.infrastructure.skills import SQLiteSkillRepository


def sqlite_message_repositories(db: AsyncSession, *, owned: bool = False) -> MessageRepositories:
    return MessageRepositories(
        agents=SQLiteAgentRepository(db),
        sessions=SQLiteSessionRepository(db),
        messages=SQLiteSessionMessageRepository(db),
        tasks=SQLiteTaskRepository(db),
        skills=SQLiteSkillRepository(db),
        release_read_transaction=db.rollback if owned else None,
    )


def sqlite_sessions_for(parent: SQLiteTaskRepository):
    """Open independent sessions on the database that owns this task repository."""
    bind = parent.session.bind
    if isinstance(bind, AsyncConnection):
        bind = bind.engine
    return partial(AsyncSessionLocal, bind=bind) if bind is not None else AsyncSessionLocal


@asynccontextmanager
async def isolated_message_repositories(parent: SQLiteTaskRepository):
    async with sqlite_sessions_for(parent)() as db:
        yield sqlite_message_repositories(db, owned=True)


@asynccontextmanager
async def background_task_completion(task_repo, completion: TaskCompletionService, *, sessions=None):
    """An interrupt may outlive the SQLite session used by the original runner."""
    if sessions is None and not isinstance(task_repo, SQLiteTaskRepository):
        yield task_repo, completion
        return
    open_session = sessions or sqlite_sessions_for(task_repo)
    async with open_session() as db:
        tasks = SQLiteTaskRepository(db)
        messages = completion.message_repo
        chat_sessions = completion.session_repo
        if sessions is not None or isinstance(messages, SQLiteSessionMessageRepository):
            messages = SQLiteSessionMessageRepository(db)
        if sessions is not None or isinstance(chat_sessions, SQLiteSessionRepository):
            chat_sessions = SQLiteSessionRepository(db)
        yield tasks, completion.with_repositories(messages, tasks, chat_sessions)
