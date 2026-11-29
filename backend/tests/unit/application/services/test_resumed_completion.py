"""The registered resume callback must finish through the ordinary message/event path."""
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_lifecycle import AgentLoopLifecycle
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.task.entity import Task, TaskStatus
from src.infrastructure.agent import graph_resume_manager
from src.infrastructure.database.models.agent_model import SessionMessageModel
from src.infrastructure.repositories.sqlite_session_message_repo import SQLiteSessionMessageRepository


@pytest.mark.parametrize(
    ("result", "expected_status", "terminal", "text"),
    [
        ({"final_result": "done"}, TaskStatus.COMPLETED, "task:completed", "done"),
        ({"error": "failed turn"}, TaskStatus.FAILED, "task:failed", "failed turn"),
    ],
)
@pytest.mark.parametrize("publication_fails", [False, True])
async def test_resumed_turn_saves_history_and_one_replayable_terminal_event(
    tmp_path, monkeypatch, result, expected_status, terminal, text, publication_fails,
):
    manager = graph_resume_manager.GraphResumeManager()
    monkeypatch.setattr(graph_resume_manager, "get_default_resume_manager", lambda: manager)
    task = Task(message="question", session_id="s1")
    storage = SessionFileStorage(str(tmp_path / "sessions"))
    task_dir = storage.create_task_dir("s1", task.id)
    storage.write_user_msg(task_dir, {"content": "question"})
    events = StreamEventService(storage)
    events.set_task_dir(task.id, task_dir)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SessionMessageModel.__table__.create)
        async with async_sessionmaker(engine)() as db:
            messages = SQLiteSessionMessageRepository(db)
            tasks = AsyncMock()
            publisher = AsyncMock()
            if publication_fails:
                publisher.publish.side_effect = OSError("event transport unavailable")
            completion = TaskCompletionService(
                messages, tasks, event_publisher=publisher, file_storage=storage,
            )
            lifecycle = AgentLoopLifecycle(tasks, completion)
            await lifecycle.handle_interrupt(task, "s1", None, {}, events, task_dir=str(task_dir))
            context = await manager.get(task.id)
            await context.on_complete(result)

            history = await messages.list_by_session("s1")
            assert [(item.role.value, item.content) for item in history] == [
                ("user", "question"), ("assistant", text),
            ]
            assert task.status is expected_status
            replay = [json.loads(event) for event in await events.get_all_events(task.id)]
            assert [event["event_type"] for event in replay] == [
                "phase:changed", "session:message:saved", terminal,
            ]
    finally:
        await engine.dispose()
