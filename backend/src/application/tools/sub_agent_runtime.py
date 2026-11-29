"""Select the repository scope for one session_spawn invocation."""

from contextlib import asynccontextmanager
from typing import Any, Protocol, runtime_checkable

from src.application.message_repositories import MessageRepositories
from src.infrastructure.repositories.message_repositories import isolated_message_repositories
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository


@runtime_checkable
class SubAgentRuntimeBuilder(Protocol):
    def build_sub_agent_use_case(self, repos: MessageRepositories) -> Any: ...


@asynccontextmanager
async def sub_agent_runtime_scope(send_message_use_case, task_repo):
    if isinstance(task_repo, SQLiteTaskRepository) and isinstance(send_message_use_case, SubAgentRuntimeBuilder):
        async with isolated_message_repositories(task_repo) as repos:
            child = send_message_use_case.build_sub_agent_use_case(repos)
            if child is not None:
                yield child, repos.tasks
                return
    yield send_message_use_case, task_repo
