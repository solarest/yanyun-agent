import asyncio
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessageChunk
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_lifecycle import AgentLoopLifecycle
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.agent.entity import Agent
from src.domain.task.entity import Task, TaskStatus
from src.infrastructure.agent import graph_resume_manager as resumes
from src.infrastructure.agent.file_backed_saver import FileBackedSaver
from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder
from src.infrastructure.database import session as database
from src.infrastructure.database.models.agent_model import (
    SessionMessageModel,
    SessionModel,
    TaskModel,
)
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.infrastructure.tools.confirmation.store import PendingApprovalRegistry
from src.presentation import dependencies
from src.presentation.routes import sse_stream, tasks


@pytest.fixture
async def local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tasks.db'}")
    entered, exited, late = [], [], []

    class OwnedSession(AsyncSession):
        async def __aenter__(self):
            entered.append(self)
            return await super().__aenter__()

        async def __aexit__(self, *args):
            exited.append(self)
            return await super().__aexit__(*args)

        async def execute(self, *args, **kwargs):
            if self in exited:
                late.append(self)
            return await super().execute(*args, **kwargs)

    try:
        async with engine.begin() as conn:
            for model in (TaskModel, SessionModel, SessionMessageModel):
                await conn.run_sync(model.__table__.create)
        monkeypatch.setattr(
            database,
            "AsyncSessionLocal",
            async_sessionmaker(engine, class_=OwnedSession, close_resets_only=False),
        )
        sessions = async_sessionmaker(engine)
        manager = resumes.GraphResumeManager()
        monkeypatch.setattr(resumes, "get_default_resume_manager", lambda: manager)
        storage = SessionFileStorage()
        events = StreamEventService(storage)
        item = Task(id="task", session_id="session", status=TaskStatus.RUNNING, message="local")
        async with sessions() as db:
            await SQLiteTaskRepository(db).add(item)
        directory = storage.create_task_dir(item.session_id, item.id)
        storage.write_user_msg(directory, {"content": "local"})
        events.set_task_dir(item.id, directory)
        yield SimpleNamespace(
            sessions=sessions,
            item=item,
            manager=manager,
            storage=storage,
            events=events,
            directory=directory,
            entered=entered,
            exited=exited,
            late=late,
        )
    finally:
        await engine.dispose()


def config(local):
    return {
        "configurable": {
            "thread_id": local.item.id,
            "checkpointer_file": str(local.directory / "checkpointer.json"),
        }
    }


def saver(local):
    return FileBackedSaver(
        file_path=str(local.directory / "checkpointer.json"), thread_id=local.item.id
    )


async def reconnect(local):
    running = {}
    await sse_stream._try_resume_task(local.item.id, local.events, running)
    if handle := running.get(local.item.id):
        await asyncio.wait_for(handle, 3)
    await asyncio.sleep(0)


@pytest.mark.parametrize(
    "error, status, terminal",
    [
        (None, TaskStatus.COMPLETED, "task:completed"),
        ("offline error", TaskStatus.FAILED, "task:failed"),
    ],
)
async def test_default_graph_complete_checkpoint_reconciles_history_and_closes_db(
    local, error, status, terminal
):
    graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    cfg = config(local)
    await graph.aupdate_state(
        cfg,
        {
            "task_id": local.item.id,
            "messages": [],
            "phase": "done",
            "current_turn": 3,
            "should_end": True,
            "final_result": None if error else "local result",
            "error": error,
        },
        as_node="llm_call",
    )
    assert not (await graph.aget_state(cfg)).next
    await reconnect(local)
    await reconnect(local)
    async with local.sessions() as db:
        item = await SQLiteTaskRepository(db).get_by_id(local.item.id)
        history = await SQLiteSessionMessageRepository(db).list_by_session(item.session_id)
    assert not local.late
    assert set(local.entered) == set(local.exited)
    assert (item.status, item.current_turn, item.result, item.error) == (
        status,
        3,
        None if error else "local result",
        error,
    )
    assert [(m.role.value, m.content) for m in history] == [
        ("user", "local"),
        ("assistant", error or "local result"),
    ]
    assert [e["type"] for e in local.storage.read_events(local.directory)] == [
        "phase:changed",
        "session:message:saved",
        terminal,
    ]


@pytest.mark.parametrize("error", [None, "offline provider error"])
async def test_reconnect_recovers_default_runners_result_before_database_commit(local, error):
    class StopBeforeCommit(BaseException):
        pass

    calls = []

    class OfflineModel:
        async def astream(self, messages, **kwargs):
            calls.append(messages)
            if error:
                raise RuntimeError(error)
            yield AIMessageChunk(content="recorded answer")

    AgentWorkflowBuilder.reset()
    try:
        async with local.sessions() as db:
            runner = AgentLoopRunner(
                agent_repo=SimpleNamespace(get_by_id=AsyncMock(return_value=Agent(name="Offline"))),
                llm_provider=SimpleNamespace(create_chat_model=lambda **kwargs: OfflineModel()),
                prompt_context=None,
                message_repo=SQLiteSessionMessageRepository(db),
                skill_repo=None,
                task_repo=SQLiteTaskRepository(db),
                session_repo=None,
                event_emitter=local.events,
                tool_registry=None,
                workflow_builder=None,
                task_completion_service=SimpleNamespace(finalize=AsyncMock(side_effect=StopBeforeCommit)),
                file_storage=local.storage,
            )
            with pytest.raises(StopBeforeCommit):
                await runner.run(
                    agent_id="agent", session_id=local.item.session_id, task=local.item,
                    content="local", model="offline", max_turns=3, workspace=str(local.directory),
                    task_dir=str(local.directory),
                )
    finally:
        AgentWorkflowBuilder.reset()

    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(local.item.id)).status is TaskStatus.RUNNING
        assert await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id) == []
    await reconnect(local)
    await reconnect(local)
    async with local.sessions() as db:
        item = await SQLiteTaskRepository(db).get_by_id(local.item.id)
        history = await SQLiteSessionMessageRepository(db).list_by_session(item.session_id)
    assert item.status is (TaskStatus.FAILED if error else TaskStatus.COMPLETED)
    assert (item.result, item.error) == (None if error else "recorded answer", error)
    assert [(m.role.value, m.content) for m in history] == [
        ("user", "local"), ("assistant", error or "recorded answer"),
    ]
    recorded = [event["type"] for event in local.storage.read_events(local.directory)]
    assert recorded.count("session:message:saved") == 1
    assert recorded.count("task:failed" if error else "task:completed") == 1
    assert len(calls) == 1
    graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    assert (await graph.aget_state(config(local))).next == ()


@pytest.mark.parametrize("last_node", ["context_compact", "tool_execute"])
async def test_offline_reconnect_advances_local_work_then_waits_at_model(local, last_node):
    graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    cfg = config(local)
    await graph.aupdate_state(
        cfg,
        {
            "task_id": local.item.id,
            "messages": [],
            "phase": "thinking",
            "current_turn": 1,
            "max_turns": 5,
            "should_end": False,
        },
        as_node=last_node,
    )
    before = await graph.aget_state(cfg)
    assert before.next == (
        ("save_checkpoint",) if last_node == "context_compact" else ("context_compact",)
    )
    # Older runners could finish writing this debug file before committing the database.
    local.storage.write_checkpoint(local.directory, {
        "task_id": local.item.id, "is_complete": True, "should_end": True,
        "current_turn": 2, "final_result": "debug output",
    }, turn_number=2)
    await reconnect(local)
    fresh_graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    assert (await fresh_graph.aget_state(cfg)).next == ("llm_call",)
    async with local.sessions() as db:
        assert (
            await SQLiteTaskRepository(db).get_by_id(local.item.id)
        ).status is TaskStatus.RUNNING
        assert await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id) == []


class LocalState(TypedDict):
    final_result: str


def approval_graph(task_id, *, fail=False):
    graph = StateGraph(LocalState)

    def decide(state):
        choice = interrupt({"taskId": task_id, "toolCallId": "expected"})
        if fail:
            raise RuntimeError("local failure")
        return {"final_result": choice}

    graph.add_node("local_approval", decide)
    graph.add_edge(START, "local_approval")
    graph.add_edge("local_approval", END)
    return graph


async def test_reconnect_never_invokes_a_persisted_pending_interrupt(local, monkeypatch):
    builder = approval_graph(local.item.id)
    cfg = config(local)
    initial = builder.compile(checkpointer=saver(local))
    await initial.ainvoke({"final_result": ""}, cfg)
    disk = local.directory / "checkpointer.json"
    before = disk.read_bytes()
    calls = []

    def load(checkpointer):
        graph = builder.compile(checkpointer=checkpointer)
        invoke = graph.ainvoke

        async def counted(*args, **kwargs):
            calls.append(1)
            return await invoke(*args, **kwargs)

        graph.ainvoke = counted
        return graph

    monkeypatch.setattr(AgentWorkflowBuilder, "build_with_checkpointer", load)
    await reconnect(local)
    assert calls == []
    assert disk.read_bytes() == before
    async with local.sessions() as db:
        assert (
            await SQLiteTaskRepository(db).get_by_id(local.item.id)
        ).status == TaskStatus.RUNNING
    assert not local.storage.read_events(local.directory)


@pytest.mark.parametrize(
    "warm", [True, False], ids=["live-graph", "registered-card-with-disk-graph"]
)
@pytest.mark.parametrize("fail", [False, True])
async def test_explicit_approval_resumes_current_call_once_and_closes_correctly(
    local, fail, warm, monkeypatch
):
    cfg = config(local)
    builder = approval_graph(local.item.id, fail=fail)
    graph = builder.compile(checkpointer=saver(local))
    monkeypatch.setattr(
        AgentWorkflowBuilder,
        "build_with_checkpointer",
        lambda saved: builder.compile(checkpointer=saved),
    )
    await graph.ainvoke({"final_result": ""}, cfg)
    registry = PendingApprovalRegistry()
    await registry.register(local.item.id, "expected")
    app = FastAPI()
    app.include_router(tasks.router)
    app.state.event_service = local.events
    app.state.running_tasks = {}
    app.dependency_overrides[dependencies.get_pending_approval_registry] = lambda: registry
    if warm:
        async with database.AsyncSessionLocal() as db:
            repo = SQLiteTaskRepository(db)
            completion = TaskCompletionService(
                SQLiteSessionMessageRepository(db), repo, file_storage=local.storage
            )
            lifecycle = AgentLoopLifecycle(repo, completion)
            await lifecycle.handle_interrupt(
                local.item,
                local.item.session_id,
                graph,
                cfg,
                local.events,
                task_dir=str(local.directory),
            )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        endpoint = f"/api/tasks/{local.item.id}/approvals"
        payload = {"toolCallId": "expected", "decision": "deny"}
        responses = await asyncio.gather(
            client.post(endpoint, json=payload), client.post(endpoint, json=payload)
        )
        assert sorted(res.status_code for res in responses) == [200, 404]
    for _ in range(300):
        if not await local.manager.get(local.item.id):
            break
        await asyncio.sleep(0.005)
    async with local.sessions() as db:
        item = await SQLiteTaskRepository(db).get_by_id(local.item.id)
        history = await SQLiteSessionMessageRepository(db).list_by_session(item.session_id)
    assert item.status is (TaskStatus.FAILED if fail else TaskStatus.COMPLETED)
    assert [m.content for m in history] == ([] if fail else ["local", "deny"])
    expected = "task:failed" if fail else "task:completed"
    assert [e["type"] for e in local.storage.read_events(local.directory)].count(expected) == 1
    assert not local.late
    assert set(local.entered) == set(local.exited)


async def test_nested_terminal_checkpoint_keeps_parent_chat_history_separate(local):
    task = Task(id="child", session_id=local.item.session_id, status=TaskStatus.RUNNING)
    async with local.sessions() as db:
        await SQLiteTaskRepository(db).add(task)
    directory = local.storage.create_sub_agent_dir(local.directory, task.id)
    path = directory / "checkpointer.json"
    graph = AgentWorkflowBuilder.build_with_checkpointer(
        FileBackedSaver(file_path=str(path), thread_id=task.id)
    )
    cfg = {"configurable": {"thread_id": task.id, "checkpointer_file": str(path)}}
    await graph.aupdate_state(
        cfg,
        {
            "task_id": task.id,
            "messages": [],
            "should_end": True,
            "final_result": "child result",
        },
        as_node="llm_call",
    )
    # Older task folders may have a checkpoint before their first event.
    (directory / "events.jsonl").unlink(missing_ok=True)
    running = {}
    await sse_stream._try_resume_task(task.id, local.events, running)
    await asyncio.wait_for(running[task.id], 3)
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(task.id)).result == "child result"
        assert await SQLiteSessionMessageRepository(db).list_by_session(task.session_id) == []
    assert [e["type"] for e in local.storage.read_events(directory)] == [
        "phase:changed",
        "task:completed",
    ]
    assert local.storage.read_events(local.directory) == []


async def test_task_only_cold_api_finishes_after_its_callers_session_exits(local, monkeypatch):
    release = asyncio.Event()
    builder = StateGraph(LocalState)

    async def wait_for_caller(state):
        choice = interrupt("local question")
        await release.wait()
        return {"final_result": choice}

    builder.add_node("question", wait_for_caller)
    builder.add_edge(START, "question")
    builder.add_edge("question", END)
    graph = builder.compile(checkpointer=saver(local))
    await graph.ainvoke({"final_result": ""}, config(local))
    monkeypatch.setattr(
        AgentWorkflowBuilder,
        "build_with_checkpointer",
        lambda saved: builder.compile(checkpointer=saved),
    )
    async with database.AsyncSessionLocal() as caller:
        assert await local.manager.resume(
            local.item.id, "local answer", local.storage, SQLiteTaskRepository(caller)
        )
    release.set()
    async with asyncio.timeout(3):
        while await local.manager.owns(local.item.id):
            await asyncio.sleep(0)
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(local.item.id)).result == "local answer"
        assert await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id) == []
    assert not local.late
