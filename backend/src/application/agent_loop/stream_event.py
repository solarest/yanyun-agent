"""应用层 - SSE 事件服务

职责：
1. 发射事件：生成序列号、构建 DTO、持久化到文件、推送
2. 订阅管理：多客户端订阅同一任务
3. 断线重连：支持 last-event-id 补发
"""

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Dict, List
from weakref import WeakValueDictionary

from src.application.dtos.event_dto import SSEEventDTO
from src.domain.entities.event_types import AgentEventType
from src.domain.services import IEventEmitter
from src.domain.task.entity import Task

logger = logging.getLogger(__name__)


class StreamEventService(IEventEmitter):
    """SSE 事件服务 — 应用层

    事件持久化到本地文件 (events.jsonl)，同时推送至订阅者队列。
    """

    def __init__(
        self,
        file_storage=None,
        chunk_flush_size: int = 10,
        load_task: Callable[[str], Awaitable[Task | None]] | None = None,
    ):
        self._file_storage = file_storage
        self._load_task = load_task
        self._task_dirs: Dict[str, Path] = {}
        self._subscribers: Dict[str, List[asyncio.Queue]] = defaultdict(list)
        self._sequences: Dict[str, int] = defaultdict(int)
        self._chunk_buffers: Dict[str, deque[SSEEventDTO]] = defaultdict(deque)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._chunk_flush_size = chunk_flush_size

    def start_task_stream(self, session_id: str, task_id: str) -> None:
        if self._file_storage is None:
            return
        try:
            directory = self._file_storage.prepare_event_dir(session_id, task_id)
            if directory is not None:
                self.set_task_dir(task_id, directory)
        except OSError:
            self._sequences.setdefault(task_id, 0)
            logger.warning("Could not open the task event log for %s", task_id, exc_info=True)

    def set_task_dir(self, task_id: str, task_dir: Path) -> None:
        """Register the file storage directory for a task."""
        if self._task_dirs.get(task_id) == task_dir:
            return
        if self._file_storage is not None:
            records = self._file_storage.read_events(task_dir)
            disk_sequence = max((int(record["seq"]) for record in records), default=0)
            self._sequences[task_id] = max(self._sequences.get(task_id, 0), disk_sequence)
        self._task_dirs[task_id] = task_dir

    async def _locate_task(self, task_id: str) -> None:
        if self._file_storage is None or self._load_task is None:
            return
        task = await self._load_task(task_id)
        if task is not None and task.session_id and task_id not in self._task_dirs:
            directory = self._file_storage.find_task_dir(task.session_id, task.id)
            if directory is not None:
                self.set_task_dir(task_id, directory)

    def remove_task_dir(self, task_id: str) -> None:
        """Remove the registered task directory (cleanup to prevent memory leak)."""
        self._task_dirs.pop(task_id, None)

    def _get_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[task_id] = lock
        return lock

    def _save_event(self, task_id: str, event: SSEEventDTO) -> None:
        task_dir = self._task_dirs.get(task_id)
        if task_dir is None:
            return
        if self._file_storage is None:
            return
        self._file_storage.append_event(task_dir, {
            "seq": int(event.id),
            "type": event.event_type,
            "data": event.data,
        })

    def _flush_chunks_locked(self, task_id: str) -> None:
        chunks = self._chunk_buffers.get(task_id)
        while chunks:
            self._save_event(task_id, chunks[0])
            chunks.popleft()

    async def emit(self, task_id: str, event_type: str, payload: Dict[str, Any]) -> None:
        """发射事件 — 从任何 Node 或 UseCase 调用

        Args:
            task_id: 任务 ID
            event_type: 事件类型 (如 AgentEventType.LLM_CHUNK, AgentEventType.TOOL_RESULT)
            payload: 事件载荷
        """
        async with self._get_lock(task_id):
            if task_id not in self._task_dirs and task_id not in self._sequences:
                await self._locate_task(task_id)
            self._sequences[task_id] += 1
            seq = self._sequences[task_id]

            event = SSEEventDTO.create(task_id, seq, event_type, payload)

            if event.event_type == AgentEventType.LLM_CHUNK:
                self._chunk_buffers[task_id].append(event)
                if len(self._chunk_buffers[task_id]) >= self._chunk_flush_size:
                    self._flush_chunks_locked(task_id)
            else:
                self._flush_chunks_locked(task_id)
                self._save_event(task_id, event)

        event_json = event.model_dump_json()
        for queue in list(self._subscribers.get(task_id, [])):
            await queue.put(event_json)

    async def emit_phase_changed(
        self,
        task_id: str,
        new_phase: str,
        previous_phase: str,
        turn: int,
    ) -> None:
        """发射阶段变更事件。"""
        await self.emit(
            task_id,
            AgentEventType.PHASE_CHANGED,
            {
                "phase": new_phase,
                "previousPhase": previous_phase,
                "turn": turn,
            },
        )

    async def emit_llm_chunk(
        self,
        task_id: str,
        turn: int,
        text: str,
    ) -> None:
        """发射流式输出片段。"""
        await self.emit(
            task_id,
            AgentEventType.LLM_CHUNK,
            {
                "turn": turn,
                "text": text,
                "delta": True,
            },
        )

    async def emit_thinking_chunk(
        self,
        task_id: str,
        turn: int,
        text: str,
    ) -> None:
        """发射深度思考流式输出片段。"""
        await self.emit(
            task_id,
            AgentEventType.THINKING_CHUNK,
            {
                "turn": turn,
                "text": text,
                "delta": True,
            },
        )

    async def subscribe(self, task_id: str) -> asyncio.Queue:
        """订阅任务事件流

        Args:
            task_id: 任务 ID

        Returns:
            事件队列
        """
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers[task_id].append(queue)
        return queue

    async def unsubscribe(self, task_id: str, queue: asyncio.Queue) -> None:
        """取消订阅

        Args:
            task_id: 任务 ID
            queue: 要取消的队列
        """
        if task_id in self._subscribers:
            self._subscribers[task_id].remove(queue)
            if not self._subscribers[task_id]:
                del self._subscribers[task_id]

    async def get_all_events(self, task_id: str) -> List[str]:
        """获取任务的所有事件。"""
        return await self._read_events(task_id)

    async def get_events_after(self, task_id: str, last_event_id: str) -> List[str]:
        """获取指定序列号之后的事件。"""
        return await self._read_events(task_id, int(last_event_id))

    async def _read_events(self, task_id: str, last_seq: int | None = None) -> List[str]:
        async with self._get_lock(task_id):
            if task_id not in self._task_dirs:
                await self._locate_task(task_id)
            self._flush_chunks_locked(task_id)
            directory = self._task_dirs.get(task_id)
            if directory is None or self._file_storage is None:
                return []
            records = self._file_storage.read_events(directory, last_event_id=last_seq)
            return [
                SSEEventDTO(
                    id=str(record["seq"]),
                    event_type=record["type"],
                    data=record.get("data", {}),
                    timestamp=record.get("timestamp", ""),
                ).model_dump_json()
                for record in sorted(records, key=lambda record: record["seq"])
            ]
