"""表现层 - SSE 流式路由"""

import asyncio
import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from src.application.dtos.event_dto import normalize_event_type, to_sse_event_name

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("/{task_id}/stream")
async def stream_events(task_id: str, request: Request):
    """SSE 事件流端点

    客户端连接后：
    1. 先订阅实时队列（防止回放期间丢失新事件）
    2. 回放已有事件（处理晚于任务启动的连接）
    3. 对于 RUNNING 任务，尝试从 checkpointer.json 恢复执行
    4. 从队列读取新事件（跳过已回放的）
    """
    event_service = request.app.state.event_service
    running_tasks = getattr(request.app.state, "running_tasks", {})

    def has_execution() -> bool:
        handle = running_tasks.get(task_id)
        return handle is not None and not handle.done()

    try:
        last_seq = max(0, int(request.headers.get("last-event-id", "0")))
    except ValueError:
        last_seq = 0

    def format_sse(event_json: str) -> str:
        """将 JSON 格式的事件转换为 SSE 协议字符串"""
        event = json.loads(event_json)
        event["event_type"] = normalize_event_type(str(event.get("event_type", "message")))
        normalized_json = json.dumps(event, ensure_ascii=False)
        return (
            f"id: {event['id']}\n"
            f"event: {to_sse_event_name(event['event_type'])}\n"
            f"data: {normalized_json}\n\n"
        )

    async def event_generator():
        queue = await event_service.subscribe(task_id)
        max_replayed_seq = last_seq

        try:
            # === 1. 回放已有事件 ===
            if last_seq:
                existing_events = await event_service.get_events_after(task_id, str(last_seq))
            else:
                existing_events = await event_service.get_all_events(task_id)

            for event_json in existing_events:
                event_data = json.loads(event_json)
                seq = int(event_data.get("id", "0"))
                if seq > max_replayed_seq:
                    max_replayed_seq = seq
                yield format_sse(event_json)

            # === 2. 尝试恢复 RUNNING 任务的 graph 执行 ===
            if not has_execution():
                await _try_resume_task(task_id, event_service, running_tasks)

            # === 3. 实时事件流（跳过已回放的） ===
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event_json = await asyncio.wait_for(queue.get(), timeout=15.0)
                    event_data = json.loads(event_json)
                    seq = int(event_data.get("id", "0"))
                    if seq > max_replayed_seq:
                        max_replayed_seq = seq
                        yield format_sse(event_json)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            await event_service.unsubscribe(task_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _try_resume_task(task_id: str, event_service, running_tasks) -> None:
    """Resume the local portion of an unowned RUNNING task from its stored checkpoint."""
    from src.application.services.session_file_storage import SessionFileStorage
    from src.infrastructure.agent.checkpoint_recovery import StoredCheckpoint
    from src.infrastructure.agent.graph_resume_manager import get_default_resume_manager
    from src.infrastructure.database.session import AsyncSessionLocal

    try:
        checkpoint = await StoredCheckpoint.load(
            task_id, AsyncSessionLocal, SessionFileStorage(), event_service,
        )
    except Exception:
        logger.exception("Could not load checkpoint for task %s", task_id)
        return
    if checkpoint is None or await get_default_resume_manager().owns(task_id):
        return
    # Other subscriptions can acquire this task during the lookup.
    current = running_tasks.get(task_id)
    if current is not None and not current.done():
        return
    event_service.set_task_dir(task_id, checkpoint.directory)
    handle = asyncio.create_task(checkpoint.reconnect())
    running_tasks[task_id] = handle

    def release(finished: asyncio.Task) -> None:
        if running_tasks.get(task_id) is finished:
            running_tasks.pop(task_id)

    handle.add_done_callback(release)
