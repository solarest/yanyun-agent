"""Deferred conversation messages as observed by a separate SQLite connection."""

import asyncio
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.agent_loop.event_types import AgentEventType
from src.domain.session import SessionMessage, SessionMessageRole
from src.domain.task.entity import Task, TaskStatus
from src.infrastructure.database.models.agent_model import SessionMessageModel
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'messages.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SessionMessageModel.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def task():
    return Task(id="task-1", session_id="session-1", status=TaskStatus.RUNNING)


@pytest.fixture
def storage(tmp_path):
    return SessionFileStorage(str(tmp_path / "sessions"))


async def committed_messages(sessions, session_id):
    async with sessions() as reader:
        return await SQLiteSessionMessageRepository(reader).list_by_session(session_id)


class RecordingEmitter:
    def __init__(self, sessions, session_id):
        self.sessions = sessions
        self.session_id = session_id
        self.events = []
        self.messages_at_saved = []

    async def emit_phase_changed(self, *args):
        self.events.append(AgentEventType.PHASE_CHANGED)

    async def emit(self, task_id, event_type, payload):
        self.events.append(event_type)
        if event_type == AgentEventType.SESSION_MESSAGE_SAVED:
            rows = await committed_messages(self.sessions, self.session_id)
            self.messages_at_saved.append(([m.id for m in rows], payload["message"]["id"]))


async def test_failed_second_insert_rolls_back_and_same_writer_can_retry(sessions, storage, task):
    directory = storage.create_task_dir(task.session_id, task.id)
    storage.write_user_msg(directory, {"content": "Question"})
    async with sessions.begin() as setup:
        await setup.execute(
            text("""
            CREATE TRIGGER reject_assistant BEFORE INSERT ON session_messages
            WHEN NEW.role = 'assistant' BEGIN SELECT RAISE(ABORT, 'rejected assistant'); END
        """)
        )

    emitter = RecordingEmitter(sessions, task.session_id)
    async with sessions() as writer:
        service = TaskCompletionService(
            SQLiteSessionMessageRepository(writer), file_storage=storage
        )
        args = {
            "task": task,
            "session_id": task.session_id,
            "task_dir": directory,
            "result": {"final_result": "Answer"},
            "event_emitter": emitter,
        }
        with pytest.raises(IntegrityError, match="rejected assistant"):
            await service.finalize(**args)
        assert await committed_messages(sessions, task.session_id) == []
        assert emitter.events == []
        assert storage.read_user_msg(directory)["content"] == "Question"

        async with sessions.begin() as setup:
            await setup.execute(text("DROP TRIGGER reject_assistant"))
        await service.finalize(**args)

    user, assistant = await committed_messages(sessions, task.session_id)
    assert (user.role, user.content, user.task_id) == (SessionMessageRole.USER, "Question", task.id)
    assert (assistant.role, assistant.content, assistant.task_id) == (
        SessionMessageRole.ASSISTANT,
        "Answer",
        task.id,
    )
    assert emitter.messages_at_saved == [([user.id, assistant.id], assistant.id)]
    assert emitter.events == [
        AgentEventType.PHASE_CHANGED,
        AgentEventType.SESSION_MESSAGE_SAVED,
        AgentEventType.TASK_COMPLETED,
    ]


async def test_concurrent_and_repeated_finalize_keep_the_original_pair(sessions, storage, task):
    directory = storage.create_task_dir(task.session_id, task.id)
    storage.write_user_msg(directory, {"content": "Question"})

    async def finalize(answer):
        async with sessions() as writer:
            service = TaskCompletionService(
                SQLiteSessionMessageRepository(writer), file_storage=storage
            )
            await service.finalize(
                task=task,
                session_id=task.session_id,
                task_dir=directory,
                result={"final_result": answer},
            )

    await asyncio.gather(finalize("First"), finalize("First"))
    user, assistant = await committed_messages(sessions, task.session_id)
    assert [user.content, assistant.content] == ["Question", "First"]
    await finalize("Repeated")
    rows = await committed_messages(sessions, task.session_id)
    assert [(m.id, m.content) for m in rows] == [(user.id, "Question"), (assistant.id, "First")]


async def test_existing_user_keeps_its_id_content_and_timestamp(sessions, storage, task):
    directory = storage.create_task_dir(task.session_id, task.id)
    storage.write_user_msg(directory, {"content": "File from an older run"})
    legacy = SessionMessage(
        id="existing-user",
        session_id=task.session_id,
        task_id=task.id,
        content="Already stored",
        created_at=datetime(2025, 2, 3),
    )
    async with sessions() as writer:
        repo = SQLiteSessionMessageRepository(writer)
        await repo.add(legacy)
        await TaskCompletionService(repo, file_storage=storage).finalize(
            task=task,
            session_id=task.session_id,
            task_dir=directory,
            result={"final_result": "Answer"},
        )

    user, assistant = await committed_messages(sessions, task.session_id)
    assert (user.id, user.created_at, user.content) == (
        legacy.id,
        legacy.created_at,
        legacy.content,
    )
    assert assistant.role == SessionMessageRole.ASSISTANT


async def test_deferred_user_keeps_identity_and_time_returned_at_send(sessions, storage):
    async with sessions() as writer:
        messages = SQLiteSessionMessageRepository(writer)
        tasks = SQLiteTaskRepository(writer)
        send = SendMessageUseCase(
            session_repo=SQLiteSessionRepository(writer),
            message_repo=messages,
            task_repo=tasks,
            file_storage=storage,
        )
        accepted = await send.execute(
            agent_id="agent-1", session_id="session-1", content="Question"
        )
        task = await tasks.get_by_id(accepted["task_id"])
        assert await committed_messages(sessions, task.session_id) == []
        await TaskCompletionService(messages, file_storage=storage).finalize(
            task=task,
            session_id=task.session_id,
            task_dir=storage.base_path / task.session_id / task.id,
            result={"final_result": "Answer"},
        )

    user, assistant = await committed_messages(sessions, task.session_id)
    assert (user.id, user.created_at) == (
        accepted["user_message"].id,
        accepted["user_message"].created_at,
    )
    assert assistant.created_at >= user.created_at


@pytest.mark.parametrize(
    ("persist", "roles"), [(True, [SessionMessageRole.ASSISTANT]), (False, [])]
)
async def test_no_deferred_user_and_subagent_keep_their_message_behavior(
    sessions, storage, task, persist, roles
):
    directory = storage.create_task_dir(task.session_id, task.id)
    if not persist:
        storage.write_user_msg(directory, {"content": "Sub-agent input"})
    async with sessions() as writer:
        await TaskCompletionService(
            SQLiteSessionMessageRepository(writer), file_storage=storage
        ).finalize(
            task=task,
            session_id=task.session_id,
            task_dir=directory,
            result={"final_result": "Answer"},
            persist_session_messages=persist,
        )
    assert [m.role for m in await committed_messages(sessions, task.session_id)] == roles
