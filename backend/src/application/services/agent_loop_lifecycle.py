"""应用层 - Agent Loop 生命周期管理

封装 graph 执行后的 4 个异常处理分支。
原作 AgentLoopRunner.run() 中 try/except 块的逻辑。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from langgraph.errors import GraphInterrupt

from src.domain.aggregates.task.task import TaskStatus
from src.application.services.task_completion_service import cancel_execution, fail_execution

if TYPE_CHECKING:
    from src.domain.aggregates.task.task import Task
    from src.domain.repositories.task_repository import ITaskRepository
    from src.domain.services import IEventEmitter
    from src.application.services.task_completion_service import TaskCompletionService

logger = logging.getLogger(__name__)


class AgentLoopLifecycle:
    """Agent Loop 生命周期处理器

    封装 graph 执行完成后的 4 种处理分支：
    - handle_normal_completion: 正常完成 → finalize task
    - handle_interrupt: 人在回路中断 → 注册 ResumeContext
    - handle_cancellation: 取消 → 更新 task 为 CANCELLED
    - handle_failure: 失败 → 更新 task 为 FAILED
    """

    def __init__(
        self,
        task_repo: Optional[ITaskRepository],
        task_completion_service: TaskCompletionService,
    ):
        self._task_repo = task_repo
        self._task_completion_service = task_completion_service

    async def handle_normal_completion(
        self,
        task: Task,
        session_id: str,
        result: dict,
        event_emitter: Optional[IEventEmitter],
        persist_session_messages: bool = True,
        task_dir: Optional[str] = None,
    ) -> None:
        """处理正常完成的 graph 执行"""
        await self._task_completion_service.finalize(
            task=task,
            session_id=session_id,
            result=result,
            event_emitter=event_emitter,
            persist_session_messages=persist_session_messages,
            task_dir=Path(task_dir) if task_dir else None,
        )

    async def handle_interrupt(
        self,
        task: Task,
        session_id: str,
        graph: Any,
        config: dict,
        event_emitter: Optional[IEventEmitter],
        persist_session_messages: bool = True,
        task_dir: Optional[str] = None,
        wait_for_completion: bool = False,
        release_read_transaction: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """处理人在回路中断（GraphInterrupt）

        注册 ResumeContext，等待用户决策后恢复。
        """
        logger.info(
            "Agent loop interrupted for task %s — awaiting user confirmation", task.id
        )

        from src.infrastructure.agent.graph_resume_manager import (
            ResumeContext,
            get_default_resume_manager,
        )

        resume_mgr = get_default_resume_manager()

        from src.infrastructure.repositories.message_repositories import background_task_completion

        async def _finish_resume(outcome: dict | Exception) -> None:
            async with background_task_completion(self._task_repo, self._task_completion_service) as (repo, service):
                active = task
                if repo is not self._task_repo:
                    active = await repo.get_by_id(task.id)
                    if active is None or active.status != TaskStatus.RUNNING:
                        return
                if isinstance(outcome, Exception):
                    await fail_execution(repo, active, outcome, event_emitter)
                    return
                try:
                    await service.finalize(
                        task=active, session_id=session_id, result=outcome, event_emitter=event_emitter,
                        persist_session_messages=persist_session_messages,
                        task_dir=Path(task_dir) if task_dir else None,
                    )
                except Exception as exc:
                    await fail_execution(repo, active, exc, event_emitter)

        ctx = ResumeContext(
            graph=graph, config=config, task_id=task.id, session_id=session_id,
            on_complete=_finish_resume, on_failure=_finish_resume,
        )
        try:
            # The resume callback can commit a terminal result as soon as registration is visible.
            if self._task_repo:
                task.status = TaskStatus.RUNNING
                await self._task_repo.update(task)
            # The committed update refreshes the row in a new read transaction.
            if release_read_transaction:
                await release_read_transaction()
            await resume_mgr.register(task.id, ctx)
            if wait_for_completion:
                await ctx.finished.wait()
        except asyncio.CancelledError:
            await resume_mgr.cancel(ctx)
            # A concurrent resume can already have committed its outcome.
            active = await self._task_repo.get_by_id(task.id) if self._task_repo else task
            if active is not None and active.status == TaskStatus.RUNNING:
                await self.handle_cancellation(active, event_emitter)
            raise
        except Exception:
            await resume_mgr.cancel(ctx)
            raise

    async def handle_cancellation(
        self,
        task: Task,
        event_emitter: Optional[IEventEmitter],
    ) -> None:
        await cancel_execution(self._task_repo, task, event_emitter)

    async def handle_failure(
        self,
        task: Task,
        error: Exception,
        event_emitter: Optional[IEventEmitter],
    ) -> None:
        await fail_execution(self._task_repo, task, error, event_emitter)
