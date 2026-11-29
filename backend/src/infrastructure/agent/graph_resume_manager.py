"""图恢复管理器。

当 LangGraph 因人在回路确认而 interrupt() 暂停时，存储恢复所需的
上下文（graph + config）；/approvals 端点收到用户决策后取回并恢复执行。

进程级单例——同一进程内初始执行与恢复使用同一 MemorySaver 实例。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langgraph.errors import GraphInterrupt
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from src.infrastructure.agent.checkpoint_recovery import StoredCheckpoint
from src.infrastructure.agent.graph_invocation import invoke_graph
from src.infrastructure.tools.confirmation.store import PendingApprovalRegistry

logger = logging.getLogger(__name__)


@dataclass
class ResumeContext:
    """一次中断的恢复上下文。"""

    graph: CompiledStateGraph
    config: dict[str, Any]
    task_id: str
    session_id: str
    # 恢复后回调：finalize task、更新状态等
    on_complete: Callable[[dict], Awaitable[None]] | None = None
    on_failure: Callable[[Exception], Awaitable[None]] | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)


class GraphResumeManager:
    """管理因 interrupt() 暂停的图执行，支持用户决策后恢复。"""

    def __init__(self) -> None:
        self._pending: dict[str, ResumeContext] = {}
        self._running: dict[str, asyncio.Task | None] = {}
        self._lock = asyncio.Lock()

    async def register(self, task_id: str, ctx: ResumeContext) -> None:
        """注册待恢复的图执行。

        同一个 task_id 重复注册会覆盖（前一次中断未恢复就再次中断的情况）。
        """
        async with self._lock:
            if previous := self._pending.get(task_id):
                # A fresh context can replace this task's checkpoint. Its caller
                # is still waiting for the same delegated execution to finish.
                ctx.finished = previous.finished
            self._pending[task_id] = ctx
            logger.info(
                "GraphResumeManager: registered task_id=%s for resume", task_id
            )

    async def get(self, task_id: str) -> ResumeContext | None:
        """获取恢复上下文（不移除，恢复完成后再 remove）。"""
        async with self._lock:
            return self._pending.get(task_id)

    async def remove(
        self, task_id: str, *, expected: ResumeContext | None = None,
        approvals: PendingApprovalRegistry | None = None, stream_id: str | None = None,
    ) -> None:
        """移除恢复上下文（图执行完成或取消后调用）。"""
        async with self._lock:
            if expected is not None and self._pending.get(task_id) is not expected:
                return
            if ctx := self._pending.pop(task_id, None):
                if approvals is not None:
                    await approvals.finish_task(task_id, stream_id)
                ctx.finished.set()
                logger.info(
                    "GraphResumeManager: removed task_id=%s", task_id
                )

    async def cancel(self, ctx: ResumeContext) -> None:
        """Cancel a delegated execution whose caller stopped waiting."""
        async with self._lock:
            current = self._pending.get(ctx.task_id)
            if current is None or current.finished is not ctx.finished:
                return
            del self._pending[ctx.task_id]
            handle = self._running.get(ctx.task_id)
            if handle is not None:
                handle.cancel()
        if handle is not None:
            await asyncio.gather(handle, return_exceptions=True)
            # A coroutine cancelled before its first step never enters _run's finally.
            async with self._lock:
                if self._running.get(ctx.task_id) is handle:
                    del self._running[ctx.task_id]
        ctx.finished.set()

    async def owns(self, task_id: str) -> bool:
        """Whether a live decision or resumption already owns this execution."""
        async with self._lock:
            return task_id in self._pending or task_id in self._running

    async def resume(
        self, task_id: str, decision: str, file_storage=None, task_repo=None,
        *, tool_call_id: str | None = None, sessions=None, event_emitter=None,
        approvals: PendingApprovalRegistry | None = None, approval_stream: str | None = None,
        require_unique_approval: bool = False,
    ) -> bool:
        """Resume a registered context or load its checkpoint using the caller's storage."""
        stream_id = approval_stream if approvals is not None and approval_stream is not None else task_id
        async with self._lock:
            if task_id in self._running:
                return False
            self._running[task_id] = None
            previous = self._pending.get(task_id)
        try:
            ctx = previous
            state = None
            if stream_id != task_id and (
                ctx is None or ctx.task_id != task_id or ctx.config["configurable"].get("thread_id") != task_id
            ):
                return False
            if ctx is None:
                if file_storage is None:
                    return False
                checkpoint = await StoredCheckpoint.load(
                    task_id, sessions, file_storage, event_emitter, task_repo=task_repo,
                )
                if checkpoint is None:
                    return False
                state = await checkpoint.state_for_resume()
                if state is None:
                    return False
                ctx = ResumeContext(
                    graph=checkpoint.graph, config=checkpoint.config, task_id=task_id,
                    session_id=checkpoint.session_id, on_complete=checkpoint.finalize,
                    on_failure=checkpoint.finalize,
                )
            value = decision
            if tool_call_id is not None:
                if state is None:
                    state = await ctx.graph.aget_state(ctx.config)
                ids = [
                    item.id for task in state.tasks for item in task.interrupts
                    if isinstance(item.value, dict) and item.value.get("taskId") == stream_id
                    and item.value.get("toolCallId") == tool_call_id
                ]
                if len(ids) != 1:
                    return False
                value = {ids[0]: decision}

            def schedule() -> asyncio.Task[None]:
                return asyncio.create_task(self._run(ctx, Command(resume=value), approvals, stream_id))

            async with self._lock:
                if self._pending.get(task_id) is not previous:
                    return False
                if approvals is None:
                    handle = schedule()
                else:
                    if tool_call_id is None:
                        return False
                    handle = await approvals.schedule_if_pending(
                        stream_id, tool_call_id, schedule, source_task_id=task_id,
                        require_unique=require_unique_approval,
                    )
                    if handle is None:
                        return False
                self._pending[task_id] = ctx
                self._running[task_id] = handle
            return True
        except Exception:
            logger.exception("Could not load a pending decision for task %s", task_id)
            return False
        finally:
            if self._running.get(task_id) is None:
                self._running.pop(task_id, None)

    async def _run(
        self, ctx: ResumeContext, command: Command, approvals: PendingApprovalRegistry | None, stream_id: str,
    ) -> None:
        task_id = ctx.task_id
        keep_pending = False
        try:
            ctx.config["configurable"]["thread_id"] = task_id
            result = await invoke_graph(ctx.graph, command, ctx.config)
            if ctx.on_complete:
                await ctx.on_complete(result)
        except GraphInterrupt:
            logger.info("Task %s interrupted again and awaits its next decision", task_id)
            if self._pending.get(task_id) is ctx:
                await self.register(task_id, ctx)
            keep_pending = True
        except asyncio.CancelledError:
            logger.info("Resumption of task %s was cancelled", task_id)
            raise
        except Exception as exc:
            logger.exception("Graph resumption failed for task %s", task_id)
            if ctx.on_failure:
                try:
                    await ctx.on_failure(exc)
                except Exception:
                    logger.exception("Could not record resumption failure for task %s", task_id)
        finally:
            if not keep_pending:
                await self.remove(task_id, expected=ctx, approvals=approvals, stream_id=stream_id)
            async with self._lock:
                if self._running.get(task_id) is asyncio.current_task():
                    del self._running[task_id]


# ── 进程级共享单例 ─────────────────────────────────────────────

_default_resume_manager: GraphResumeManager | None = None


def get_default_resume_manager() -> GraphResumeManager:
    global _default_resume_manager
    if _default_resume_manager is None:
        _default_resume_manager = GraphResumeManager()
    return _default_resume_manager
