"""Deferred conversation messages as observed by a separate SQLite connection."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.agent_loop.event_types import AgentEventType
from src.domain.events.task_events import TaskCompleted, TaskFailed
from src.domain.session import MessageStatus, Session, SessionMessage, SessionMessageRole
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


@pytest.fixture
async def chat(sessions, storage, task):
    async with sessions() as db:
        await SQLiteSessionRepository(db).add(Session(id=task.session_id, agent_id="agent"))
        send = SendMessageUseCase(
            SQLiteSessionRepository(db), SQLiteSessionMessageRepository(db),
            SQLiteTaskRepository(db), file_storage=storage,
        )
        accepted = await send.execute("agent", task.session_id, "Question")
        current = await SQLiteTaskRepository(db).get_by_id(accepted["task_id"])
    directory = storage.base_path / current.session_id / current.id
    events = StreamEventService(storage)
    events.set_task_dir(current.id, directory)
    publisher = AsyncMock()

    async def finalize(result, *, persist=True):
        async with sessions() as db:
            service = TaskCompletionService(
                SQLiteSessionMessageRepository(db), SQLiteTaskRepository(db), SQLiteSessionRepository(db),
                event_publisher=publisher, file_storage=storage,
            )
            # A retried callback can still hold the original, running Task.
            stale = replace(current)
            await service.finalize(
                task=stale, session_id=current.session_id, task_dir=directory,
                result=result, event_emitter=events, persist_session_messages=persist,
            )
            return stale

    async def read():
        async with sessions() as db:
            item = await SQLiteTaskRepository(db).get_by_id(current.id)
            chat = await SQLiteSessionRepository(db).get_by_id(current.session_id)
            messages = await SQLiteSessionMessageRepository(db).list_by_session(current.session_id)
        return item, chat, messages

    return current, directory, events, publisher, finalize, read


@pytest.mark.parametrize("input_file", ["deferred", "missing", "empty-object", "empty-content"])
@pytest.mark.parametrize("first, second", [
    ({"final_result": "one"}, {"final_result": "one"}),
    ({"final_result": "one"}, {"final_result": "two"}),
    ({"final_result": "one"}, {"error": "late error"}),
    ({"error": "failed"}, {"final_result": "late answer"}),
])
async def test_duplicate_completion_preserves_the_first_visible_turn(chat, storage, input_file, first, second):
    initial, directory, _, publisher, finalize, read = chat
    if input_file == "missing":
        (directory / "user_msg.json").unlink()
    elif input_file == "empty-object":
        storage.write_user_msg(directory, {})
    elif input_file == "empty-content":
        storage.write_user_msg(directory, {"content": ""})

    await finalize({**first, "current_turn": 2})
    task, session, history = await read()
    retry = await finalize({**second, "current_turn": 9})
    assert await read() == (task, session, history)
    assert (retry.status, retry.result, retry.error, retry.current_turn, retry.completed_at) == (
        task.status, task.result, task.error, 2, task.completed_at,
    )
    expected = first.get("final_result") or first["error"]
    assert len(history) == (1 if input_file in ("missing", "empty-object") else 2)
    assert (history[-1].content, session.last_message_preview, session.message_count) == (expected, expected, 2)
    records = storage.read_events(directory)
    terminal = "task:failed" if "error" in first else "task:completed"
    assert [r["type"] for r in records] == ["phase:changed", "session:message:saved", terminal]
    assert records[0]["data"]["turn"] == 2
    assert records[1]["data"]["message"]["id"] == history[-1].id
    assert records[-1]["data"] == {"taskId": initial.id, ("error" if "error" in first else "result"): expected}
    publisher.publish.assert_awaited_once()
    event, = publisher.publish.await_args.args
    if "error" in first:
        assert isinstance(event, TaskFailed) and event.error == expected and event.failed_at == task.completed_at
    else:
        assert isinstance(event, TaskCompleted) and event.result == expected and event.completed_at == task.completed_at


async def test_independent_finalizers_publish_only_the_winning_outcome(chat, storage):
    _, directory, _, publisher, finalize, read = chat
    one, two = await asyncio.gather(
        finalize({"error": "error one", "current_turn": 1}),
        finalize({"final_result": "answer two", "current_turn": 2}),
    )
    task, session, (_, assistant) = await read()
    assert (one.status, one.result, one.error, one.current_turn, one.completed_at) == (
        two.status, two.result, two.error, two.current_turn, two.completed_at,
    )
    assert (task.status, task.result, task.error, task.current_turn) in (
        (TaskStatus.COMPLETED, "answer two", None, 2), (TaskStatus.FAILED, None, "error one", 1),
    )
    assert assistant.content == session.last_message_preview == (task.error or task.result)
    assert session.message_count == 2
    assert len(storage.read_events(directory)) == 3
    publisher.publish.assert_awaited_once()


async def test_failed_preview_write_leaves_a_retriable_task_and_no_committed_messages(sessions, chat, storage):
    _, directory, _, publisher, finalize, read = chat
    async with sessions.begin() as db:
        await db.execute(text("""CREATE TRIGGER reject_preview BEFORE UPDATE OF last_message_preview ON sessions
            BEGIN SELECT RAISE(ABORT, 'preview unavailable'); END"""))
    with pytest.raises(IntegrityError, match="preview unavailable"):
        await finalize({"error": "uncommitted"})
    task, session, history = await read()
    assert (task.status, session.last_message_preview, session.message_count, history) == (
        TaskStatus.RUNNING, "Question", 1, [],
    )
    assert storage.read_events(directory) == []
    publisher.publish.assert_not_awaited()
    async with sessions.begin() as db:
        await db.execute(text("DROP TRIGGER reject_preview"))
    await finalize({"final_result": "committed"})
    task, session, (_, assistant) = await read()
    assert (task.result, session.last_message_preview, assistant.content, session.message_count) == (
        "committed", "committed", "committed", 2,
    )


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("failed", [True, False])
async def test_existing_assistant_for_active_legacy_task_supplies_the_terminal_outcome(sessions, chat, storage, failed, duplicate):
    task, directory, _, _, finalize, read = chat
    (directory / "user_msg.json").unlink()
    async with sessions() as db:
        tasks = SQLiteTaskRepository(db)
        active = await tasks.get_by_id(task.id)
        active.current_turn = 4
        await tasks.update(active)
        original = await SQLiteSessionMessageRepository(db).add(SessionMessage(
            session_id=task.session_id, task_id=task.id, role=SessionMessageRole.ASSISTANT,
            status=MessageStatus.ERROR if failed else MessageStatus.COMPLETED,
            error="old error" if failed else None, content="old reply",
        ))
        old_rows = [original]
        if duplicate:
            old_rows.append(await SQLiteSessionMessageRepository(db).add(replace(
                original, id="old-duplicate", content="Later historical row",
                created_at=original.created_at + timedelta(seconds=1),
            )))
    await finalize({"final_result": "unrelated retry"})
    stored, session, history = await read()
    assert history == old_rows
    assert (stored.status, stored.result, stored.error) == (
        (TaskStatus.FAILED, None, "old error") if failed else (TaskStatus.COMPLETED, "old reply", None)
    )
    assert (session.last_message_preview, session.message_count) == ("old reply", 2)
    assert (stored.current_turn, stored.completed_at) == (4, original.created_at)
    assert session.updated_at == original.created_at
    terminal = storage.read_events(directory)[-1]
    assert terminal["type"] == ("task:failed" if failed else "task:completed")
    assert terminal["data"].get("error" if failed else "result") == ("old error" if failed else "old reply")


@pytest.mark.parametrize("cancelled", [False, True], ids=["delivery-failure", "cancelled-during-delivery"])
async def test_late_runner_callback_cannot_replace_a_committed_reply(sessions, chat, storage, monkeypatch, cancelled):
    initial, directory, events, _, _, read = chat
    emit = events.emit
    failure = asyncio.CancelledError() if cancelled else OSError("stream unavailable")

    async def interrupted(task_id, event_type, payload):
        if event_type == AgentEventType.TASK_COMPLETED:
            raise failure
        await emit(task_id, event_type, payload)

    monkeypatch.setattr(events, "emit", interrupted)
    async with sessions() as db:
        messages, tasks, chats = SQLiteSessionMessageRepository(db), SQLiteTaskRepository(db), SQLiteSessionRepository(db)
        runner = AgentLoopRunner(
            agent_repo=None, llm_provider=None, prompt_context=None, message_repo=messages,
            skill_repo=None, task_repo=tasks, session_repo=chats, event_emitter=events, tool_registry=None,
            workflow_builder=None, task_completion_service=TaskCompletionService(messages, tasks, chats, file_storage=storage),
        )
        graph = SimpleNamespace(ainvoke=AsyncMock(return_value={"final_result": "saved"}))
        monkeypatch.setattr(runner._context, "build_all", AsyncMock(return_value=(
            graph, {"configurable": {"event_emitter": events}}, {},
        )))
        await runner.run(
            agent_id="agent", session_id=initial.session_id, task=initial, content="Question", model="offline",
            max_turns=1, workspace=str(directory), task_dir=str(directory),
        )
    stored, session, (_, assistant) = await read()
    assert (stored.status, stored.error, stored.result) == (TaskStatus.COMPLETED, None, "saved")
    assert assistant.content == session.last_message_preview == "saved"
    assert [item["type"] for item in storage.read_events(directory)] == [
        "task:started", "phase:changed", "session:message:saved",
    ]


async def test_empty_historical_input_file_commits_only_one_assistant(chat):
    _, directory, _, _, finalize, read = chat
    (directory / "user_msg.json").write_text("")
    await finalize({"final_result": "first"})
    await finalize({"error": "late error"})
    stored, session, history = await read()
    assert [(row.role, row.content) for row in history] == [(SessionMessageRole.ASSISTANT, "first")]
    assert (stored.result, session.last_message_preview, session.message_count) == ("first", "first", 2)


async def test_clarify_reply_keeps_its_distinct_task_result_across_retries(chat, storage):
    _, directory, _, publisher, finalize, read = chat
    await finalize({"final_result": "graph result", "tool_results": {
        "clarify-1": {"tool_name": "clarify", "output": "Which project?"},
    }})
    await finalize({"error": "late"})
    task, session, (_, assistant) = await read()
    assert assistant.content == session.last_message_preview == "Which project?"
    assert task.result == publisher.publish.await_args.args[0].result == "graph result"
    assert storage.read_events(directory)[-1]["data"]["result"] == "graph result"


async def test_subagent_duplicate_preserves_its_task_without_counting_a_chat_message(chat, storage):
    _, directory, _, publisher, finalize, read = chat
    await finalize({"error": "child failed"}, persist=False)
    await finalize({"final_result": "late"}, persist=False)
    task, session, history = await read()
    assert (task.status, task.error, history) == (TaskStatus.FAILED, "child failed", [])
    assert (session.last_message_preview, session.message_count) == ("Question", 1)
    assert [item["type"] for item in storage.read_events(directory)] == ["phase:changed", "task:failed"]
    publisher.publish.assert_awaited_once()


async def test_old_completion_preserves_a_newer_deferred_question(sessions, chat, storage):
    initial, _, _, _, finalize, read = chat
    await finalize({"final_result": "first"})
    async with sessions() as db:
        send = SendMessageUseCase(
            SQLiteSessionRepository(db), SQLiteSessionMessageRepository(db), SQLiteTaskRepository(db),
            file_storage=storage,
        )
        await send.execute("agent", initial.session_id, "next question")
    await finalize({"final_result": "late"})
    _, session, history = await read()
    assert (session.message_count, session.last_message_preview) == (3, "next question")
    assert [row.content for row in history] == ["Question", "first"]


async def test_existing_reply_keeps_its_published_full_output(chat, sessions, storage):
    task, directory, _, _, finalize, read = chat
    old = "old-output" * 6000
    candidate = "new-output" * 6000
    storage.write_tool_result_file(directory, "note", old)
    async with sessions() as db:
        await SQLiteSessionMessageRepository(db).add(SessionMessage(
            session_id=task.session_id, task_id=task.id, role=SessionMessageRole.ASSISTANT,
            content="old reply", tool_results=[{
                "id": "note", "tool_name": "review", "status": "success", "result": old[:100],
                "full_result_ref": "tool_results/note.txt",
            }],
        ))
    await finalize({"final_result": "conflict", "tool_results": {
        "note": {"tool_name": "review", "output": candidate},
        "discarded": {"tool_name": "review", "output": candidate},
    }})
    item, session, (_, assistant) = await read()
    assert item.result == session.last_message_preview == assistant.content == "old reply"
    assert (directory / assistant.tool_results[0]["full_result_ref"]).read_text() == old
    assert not (directory / "tool_results/discarded.txt").exists()


async def test_uncommitted_output_with_the_same_call_id_can_be_replaced(sessions, chat):
    _, directory, _, _, finalize, read = chat
    discarded = "uncommitted" * 6000
    winning = "committed" * 6000
    async with sessions.begin() as db:
        await db.execute(text("""CREATE TRIGGER reject_preview BEFORE UPDATE OF last_message_preview ON sessions
            BEGIN SELECT RAISE(ABORT, 'preview unavailable'); END"""))
    with pytest.raises(IntegrityError):
        await finalize({"final_result": "aborted", "tool_results": {
            "note": {"tool_name": "review", "output": discarded},
        }})
    assert (await read())[2] == []
    async with sessions.begin() as db:
        await db.execute(text("DROP TRIGGER reject_preview"))
    await finalize({"final_result": "winner", "tool_results": {
        "note": {"tool_name": "review", "output": winning},
    }})
    _, _, (_, assistant) = await read()
    assert (directory / assistant.tool_results[0]["full_result_ref"]).read_text() == winning


async def test_message_only_writer_keeps_failed_full_output_unpublished(sessions, storage, task, monkeypatch):
    directory = storage.create_task_dir(task.session_id, task.id)
    storage.write_user_msg(directory, {"content": "question"})
    output = "large" * 12000
    original_write = storage.write_tool_result_file

    def fail(*args):
        raise OSError("cannot write tool output")

    async with sessions() as db:
        completion = TaskCompletionService(SQLiteSessionMessageRepository(db), file_storage=storage)
        args = dict(task=task, session_id=task.session_id, task_dir=directory, result={
            "final_result": "answer", "tool_results": {"note": {"output": output}},
        })
        monkeypatch.setattr(storage, "write_tool_result_file", fail)
        with pytest.raises(OSError, match="cannot write"):
            await completion.finalize(**args)
        assert await committed_messages(sessions, task.session_id) == []
        monkeypatch.setattr(storage, "write_tool_result_file", original_write)
        await completion.finalize(**args)
    _, assistant = await committed_messages(sessions, task.session_id)
    assert (directory / assistant.tool_results[0]["full_result_ref"]).read_text() == output


async def test_task_without_chat_history_still_stores_long_tool_output(storage, task):
    directory = storage.create_task_dir(task.session_id, task.id)
    output = "large" * 12000
    await TaskCompletionService(None, file_storage=storage).finalize(
        task=task, session_id=task.session_id, task_dir=directory, persist_session_messages=False,
        result={"final_result": "child answer", "tool_results": {"note": {"output": output}}},
    )
    assert (directory / "tool_results/note.txt").read_text() == output


@pytest.mark.parametrize("new_answer", [False, True], ids=["deferred-question", "saved-answer"])
async def test_old_reply_recovery_keeps_a_newer_visible_preview(sessions, chat, storage, new_answer):
    old, directory, _, _, finalize_old, read = chat
    async with sessions() as db:
        messages = SQLiteSessionMessageRepository(db)
        tasks = SQLiteTaskRepository(db)
        chats = SQLiteSessionRepository(db)
        await messages.add(SessionMessage(
            session_id=old.session_id, task_id=old.id, role=SessionMessageRole.ASSISTANT, content="old reply",
        ))
        later = await SendMessageUseCase(chats, messages, tasks, file_storage=storage).execute(
            "agent", old.session_id, "later question",
        )
        if new_answer:
            new_task = await tasks.get_by_id(later["task_id"])
            await TaskCompletionService(messages, tasks, chats, file_storage=storage).finalize(
                task=new_task, session_id=old.session_id, task_dir=directory.parent / new_task.id,
                result={"final_result": "later answer"},
            )
    before = (await read())[1]
    await finalize_old({"final_result": "retry"})
    record, session, _ = await read()
    assert record.result == "old reply"
    assert session.message_count == before.message_count + 1
    assert session.last_message_preview == ("later answer" if new_answer else "later question")
    assert session.updated_at == before.updated_at


async def test_reused_assistant_id_cannot_republish_an_existing_file(sessions, storage, task):
    directory = storage.create_task_dir(task.session_id, task.id)
    message = SessionMessage(
        session_id=task.session_id, task_id=task.id, role=SessionMessageRole.ASSISTANT,
        content="original", tool_results=[{"id": "call", "full_result_ref": "tool_results/call.txt"}],
    )
    async with sessions() as db:
        repo = SQLiteSessionMessageRepository(db)
        for content in ("original", "retry"):
            candidate = replace(message, content=content)
            stored = await repo.save_reply_with_artifacts(
                None, candidate, lambda: storage.write_tool_result_file(directory, "call", content),
            )
            assert stored.content == "original"
    assert (directory / stored.tool_results[0]["full_result_ref"]).read_text() == "original"


async def test_recovered_reply_can_be_the_newest_message_after_a_later_session_edit(sessions, chat):
    from src.application.agent_loop.session_management import SessionManagementUseCase
    from src.domain.session import SessionStatus

    original, _, _, _, finalize, read = chat
    async with sessions() as db:
        messages = SQLiteSessionMessageRepository(db)
        reply = await messages.add(SessionMessage(
            session_id=original.session_id, task_id=original.id, role=SessionMessageRole.ASSISTANT,
            content="Already saved",
        ))
        management = SessionManagementUseCase(SQLiteSessionRepository(db), messages)
        edited = await management.update_session(original.session_id, title="Chosen", status="archived")
    await finalize({"final_result": "Retry"})
    await finalize({"final_result": "Repeat"})
    task, session, _ = await read()
    assert (task.result, task.completed_at) == (reply.content, reply.created_at)
    assert (session.message_count, session.last_message_preview) == (edited.message_count + 1, reply.content)
    assert (session.title, session.status, session.updated_at) == ("Chosen", SessionStatus.ARCHIVED, edited.updated_at)
