"""待审批注册表与会话许可存储（task 3.1 / 3.2）。

二者均为进程级单例：经 `presentation/dependencies.py` 的访问器获取，
顶层 / sub-agent / team 的 `ConfirmationMiddleware` 与 `/approvals` 端点
共享同一实例——见 design 决策 θ。

非阻塞版：以 SSE 流 task_id 和 tool_call_id 记录发卡的执行任务，
不再持有 Future——暂停/恢复由 LangGraph interrupt() / Command(resume=...)
机制处理。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Literal, Optional


CardState = Literal["pending", "resuming", "handled"]


class PendingApprovalRegistry:
    """Cards on an event stream, grouped by tool call and the graph that issued it."""

    def __init__(self) -> None:
        self._cards: dict[str, dict[str, dict[str, CardState]]] = {}
        self._lock = asyncio.Lock()

    async def register(
        self, task_id: str, tool_call_id: str, *, source_task_id: str | None = None,
    ) -> bool:
        source = task_id if source_task_id is None else source_task_id
        async with self._lock:
            sources = self._cards.setdefault(task_id, {}).setdefault(tool_call_id, {})
            if sources.get(source) == "resuming":
                return False
            sources[source] = "pending"
            return True

    @staticmethod
    def _resolve(sources: dict[str, CardState], source: str | None) -> str | None:
        if source is None:
            # Keep handled sources until the stream's task ends. A delayed submission
            # without a source must not select a different sibling with the same call ID.
            if len(sources) != 1:
                return None
            source = next(iter(sources))
        return source if sources.get(source) == "pending" else None

    async def resolve(
        self, task_id: str, tool_call_id: str, source_task_id: str | None = None,
    ) -> str | None:
        async with self._lock:
            sources = self._cards.get(task_id, {}).get(tool_call_id, {})
            return self._resolve(sources, source_task_id)

    async def schedule_if_pending(
        self, task_id: str, tool_call_id: str, schedule: Callable[[], asyncio.Task[None]],
        *, source_task_id: str | None = None, require_unique: bool = False,
    ) -> asyncio.Task[None] | None:
        """Recheck the selected graph and consume its decision as one operation."""
        async with self._lock:
            sources = self._cards.get(task_id, {}).get(tool_call_id, {})
            source = self._resolve(sources, None if require_unique else source_task_id)
            if source is None or (source_task_id is not None and source != source_task_id):
                return None
            handle = schedule()
            sources[source] = "resuming"

            def finished(_: asyncio.Task[None]) -> None:
                sources[source] = "handled"

            handle.add_done_callback(finished)
            return handle

    async def has(self, task_id: str, tool_call_id: str) -> bool:
        async with self._lock:
            return "pending" in self._cards.get(task_id, {}).get(tool_call_id, {}).values()

    async def consume(self, task_id: str, tool_call_id: str) -> bool:
        async with self._lock:
            sources = self._cards.get(task_id, {}).get(tool_call_id, {})
            source = self._resolve(sources, None)
            if source is None:
                return False
            sources[source] = "handled"
            return True

    async def remove(self, task_id: str, tool_call_id: str) -> None:
        await self.consume(task_id, tool_call_id)

    async def finish_task(self, task_id: str, stream_task_id: str | None = None) -> None:
        """Release a terminal task's stream and retire its outstanding forwarded cards."""
        async with self._lock:
            self._cards.pop(task_id, None)
            if stream_task_id and stream_task_id != task_id:
                for sources in self._cards.get(stream_task_id, {}).values():
                    if task_id in sources:
                        sources[task_id] = "handled"


class SessionApprovalStore:
    """会话级 allow-all 白名单：`{session_id: set[category]}`。

    同会话内（含其 sub-agent / team member）allow-all 不再追问；
    重启 / 新会话重新把关（仅内存）。
    """

    def __init__(self) -> None:
        self._allowed: dict[str, set[str]] = {}
        self._lock = asyncio.Lock()

    async def is_allowed(self, session_id: str, category: str) -> bool:
        async with self._lock:
            return category in self._allowed.get(session_id, set())

    async def allow(self, session_id: str, category: str) -> None:
        async with self._lock:
            self._allowed.setdefault(session_id, set()).add(category)


# ── 进程级共享单例 ─────────────────────────────────────────────
# 供管道工厂 build_default_pipeline 与 /approvals 端点共享同一实例——
# 否则端点解析不到 sub-agent/team 挂起的 Future（见 design 决策 θ）。

_default_registry: Optional[PendingApprovalRegistry] = None
_default_session_store: Optional[SessionApprovalStore] = None


def get_default_registry() -> PendingApprovalRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = PendingApprovalRegistry()
    return _default_registry


def get_default_session_store() -> SessionApprovalStore:
    global _default_session_store
    if _default_session_store is None:
        _default_session_store = SessionApprovalStore()
    return _default_session_store
