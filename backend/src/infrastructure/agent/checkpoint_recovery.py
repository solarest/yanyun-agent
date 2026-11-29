"""Reconcile an existing task checkpoint using independently owned database sessions."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from langgraph.errors import GraphInterrupt
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import StateSnapshot
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import (
    TaskCompletionService,
    cancel_execution,
    fail_execution,
)
from src.domain.agent_loop.event_emitter import IEventEmitter
from src.domain.task import ITaskRepository, TaskStatus
from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.workflow_builder import REQUIRES_LIVE_CONTEXT, AgentWorkflowBuilder
from src.infrastructure.repositories.message_repositories import background_task_completion
from src.infrastructure.repositories.sqlite_task_repo import read_sqlite_task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredCheckpoint:
    task_id: str
    session_id: str
    directory: Path
    graph: CompiledStateGraph
    config: dict
    services: Callable[
        [], AbstractAsyncContextManager[tuple[ITaskRepository, TaskCompletionService]]
    ]
    persist_history: bool
    events: IEventEmitter | None

    @classmethod
    async def load(
        cls,
        task_id: str,
        sessions: Callable[[], AsyncSession] | None,
        storage: SessionFileStorage,
        events: IEventEmitter | None = None,
        *,
        task_repo: ITaskRepository | None = None,
    ) -> "StoredCheckpoint | None":
        # The original Python API accepts only a task repository. Its caller expects
        # task state updates, while the application also owns chat history and events.
        persist_history = sessions is not None
        if sessions is None and task_repo is None:
            return None
        services = partial(
            background_task_completion,
            task_repo,
            TaskCompletionService(None, task_repo, file_storage=storage),
            sessions=sessions,
        )
        if sessions is not None:
            task = await read_sqlite_task(task_id, sessions=sessions)
        else:
            async with services() as (tasks, _):
                task = await tasks.get_by_id(task_id)
        if task is None or task.status != TaskStatus.RUNNING or not task.session_id:
            return None
        directory = storage.find_task_dir(task.session_id, task_id, artifact="checkpointer.json")
        if directory is None:
            return None
        path = directory / "checkpointer.json"
        saver = FileBackedSaver(file_path=str(path), thread_id=task_id)
        graph = AgentWorkflowBuilder.build_with_checkpointer(saver)
        config = {
            "configurable": {
                "thread_id": task_id,
                "checkpoint_ns": "",
                "checkpointer_file": str(path),
                "event_emitter": events,
                "event_service": events,
                "session_id": task.session_id,
                "agent_id": task.agent_id,
                "llm_model": task.model,
            }
        }
        return cls(
            task_id, task.session_id, directory, graph, config, services, persist_history, events
        )

    async def state_for_resume(self) -> StateSnapshot | None:
        """A checkpoint restores graph data. Live model and tool dependencies belong to its runner."""
        state = await self.graph.aget_state(self.config)
        if not any(task.interrupts for task in state.tasks):
            return None
        if any(
            (self.graph.nodes[name].metadata or {}).get(REQUIRES_LIVE_CONTEXT) for name in state.next
        ):
            return None
        return state

    async def finalize(self, result: dict | Exception | asyncio.CancelledError) -> None:
        # Each background decision/terminal transition owns and closes its own session.
        async with self.services() as (tasks, completion):
            task = await tasks.get_by_id(self.task_id)
            if task is None or task.status != TaskStatus.RUNNING:
                return
            if isinstance(result, asyncio.CancelledError):
                await cancel_execution(tasks, task, self.events)
            elif isinstance(result, Exception):
                await fail_execution(tasks, task, result, self.events)
            else:
                await completion.finalize(
                    task=task,
                    session_id=task.session_id,
                    result=result,
                    event_emitter=self.events,
                    persist_session_messages=(
                        self.persist_history
                        and not result.get("is_sub_agent")
                        and self.directory.parent.name != "sub_agents"
                    ),
                    task_dir=self.directory,
                )

    async def reconnect(self) -> None:
        """Read recorded outputs and advance an unfinished local snapshot step, if present."""
        try:
            snapshot = await self.graph.aget_state(self.config)
            if not snapshot.values or any(t.interrupts for t in snapshot.tasks):
                return
            if snapshot.next in {("context_compact",), ("save_checkpoint",)}:
                # This graph has no live model or tool registry after a restart.
                # Advance its local nodes and leave the next execution boundary intact.
                await self.graph.ainvoke(None, self.config, interrupt_after=["save_checkpoint"])
                snapshot = await self.graph.aget_state(self.config)
            if snapshot.next or any(t.interrupts for t in snapshot.tasks):
                logger.info(
                    "Checkpoint for %s awaits its execution context at %s",
                    self.task_id,
                    snapshot.next,
                )
                return
            await self.finalize(snapshot.values)
        except GraphInterrupt:
            return
        except asyncio.CancelledError as exc:
            await self.finalize(exc)
            raise
        except Exception:
            logger.exception("Could not reconcile checkpoint for task %s", self.task_id)
