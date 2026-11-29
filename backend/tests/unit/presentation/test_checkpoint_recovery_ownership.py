import asyncio
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage, AIMessageChunk
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_lifecycle import AgentLoopLifecycle
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.domain.agent.entity import Agent
from src.domain.entities.tool import RegisteredTool, ToolPolicy, ToolResult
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
from src.infrastructure.tools.confirmation.pipeline import build_default_pipeline
from src.infrastructure.tools.confirmation.store import PendingApprovalRegistry, SessionApprovalStore
from src.infrastructure.tools.register.registry import ToolRegistry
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
    # Simulate a SQLite write failure after the chat turn was prepared. The next
    # subscriber must be able to project the same terminal checkpoint from scratch.
    async with local.sessions.begin() as db:
        await db.execute(text("""CREATE TRIGGER reject_completion BEFORE UPDATE OF status ON tasks
            BEGIN SELECT RAISE(ABORT, 'terminal write unavailable'); END"""))
    await reconnect(local)
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(local.item.id)).status is TaskStatus.RUNNING
        assert await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id) == []
    assert local.storage.read_events(local.directory) == []
    async with local.sessions.begin() as db:
        await db.execute(text("DROP TRIGGER reject_completion"))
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


def approval_client(local, registry, running_tasks=None):
    app = FastAPI()
    app.include_router(tasks.router)
    app.state.event_service = local.events
    app.state.running_tasks = running_tasks or {}
    app.dependency_overrides[dependencies.get_pending_approval_registry] = lambda: registry
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"http://test/api/tasks/{local.item.id}/"
    )


async def wait_for_completion(local):
    async with asyncio.timeout(3):
        while await local.manager.owns(local.item.id):
            await asyncio.sleep(0)


async def register_live_graph(local, graph, cfg):
    async with database.AsyncSessionLocal() as db:
        repo = SQLiteTaskRepository(db)
        completion = TaskCompletionService(
            SQLiteSessionMessageRepository(db), repo, file_storage=local.storage
        )
        await AgentLoopLifecycle(repo, completion).handle_interrupt(
            local.item, local.item.session_id, graph, cfg, local.events,
            task_dir=str(local.directory),
        )


@pytest.mark.parametrize("warm", [True, False], ids=["live-graph", "registered-card-with-disk-graph"])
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
    payload = {"toolCallId": "expected", "decision": "deny"}
    if warm:
        # The card and its disk interrupt can both precede the live runner's registration.
        async with approval_client(local, registry, {local.item.id: asyncio.current_task()}) as client:
            early = await client.post("approvals", json=payload)
        assert early.status_code == 404
        assert early.json()["detail"]["error"]["code"] == "NO_PENDING_GRAPH"
        await register_live_graph(local, graph, cfg)
    async with approval_client(local, registry) as client:
        responses = await asyncio.gather(
            client.post("approvals", json=payload), client.post("approvals", json=payload)
        )
        assert sorted(res.status_code for res in responses) == [200, 404]
    await wait_for_completion(local)
    async with local.sessions() as db:
        item = await SQLiteTaskRepository(db).get_by_id(local.item.id)
        history = await SQLiteSessionMessageRepository(db).list_by_session(item.session_id)
    assert item.status is (TaskStatus.FAILED if fail else TaskStatus.COMPLETED)
    assert [m.content for m in history] == ([] if fail else ["local", "deny"])
    expected = "task:failed" if fail else "task:completed"
    assert [e["type"] for e in local.storage.read_events(local.directory)].count(expected) == 1
    assert not local.late
    assert set(local.entered) == set(local.exited)


async def pause_default_tool_step(local, tools, calls):
    class LocalModel:
        async def astream(self, messages, config):
            yield AIMessageChunk(content="Decision recorded")

    cfg = config(local)
    cfg["configurable"].update(
        llm=LocalModel(), tool_registry=tools, session_id=local.item.session_id,
        event_emitter=local.events,
    )
    graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    await graph.aupdate_state(
        cfg,
        {
            "task_id": local.item.id, "messages": [AIMessage(content="", tool_calls=calls)],
            "pending_tool_calls": [
                {"id": call["id"], "name": call["name"], "input": call["args"]} for call in calls
            ],
            "current_turn": 1, "max_turns": 3, "should_end": False,
        },
        as_node="llm_call",
    )
    return graph, cfg, await graph.ainvoke(None, cfg)


async def test_disk_only_default_tool_interrupt_waits_for_live_context(local):
    registry = PendingApprovalRegistry()
    tools = ToolRegistry(build_default_pipeline(registry, SessionApprovalStore()))
    shell = AsyncMock()
    tools.register(RegisteredTool(name="shell", description="", func=shell))
    tool = {"name": "shell", "id": "preview", "args": {"command": "echo preview > note.txt"}}
    graph, cfg, pause = await pause_default_tool_step(local, tools, [tool])
    assert pause["__interrupt__"][0].value["toolCallId"] == "preview"
    path = local.directory / "checkpointer.json"
    before = path.read_bytes()
    payload = {"toolCallId": "preview", "decision": "deny"}
    async with approval_client(local, registry) as client:
        unavailable = await client.post("approvals", json=payload)
        await wait_for_completion(local)
        assert unavailable.status_code == 404
        assert unavailable.json()["detail"]["error"]["code"] == "NO_PENDING_GRAPH"
        assert await registry.has(local.item.id, "preview")
        assert path.read_bytes() == before
        async with local.sessions() as db:
            repo = SQLiteTaskRepository(db)
            messages = SQLiteSessionMessageRepository(db)
            assert (await repo.get_by_id(local.item.id)).status is TaskStatus.RUNNING
            assert await messages.list_by_session(local.item.session_id) == []
        await register_live_graph(local, graph, cfg)
        assert (await client.post("approvals", json=payload)).status_code == 200
        await wait_for_completion(local)
        assert (await client.post("approvals", json=payload)).status_code == 404
    shell.assert_not_awaited()
    events = [e["type"] for e in local.storage.read_events(local.directory)]
    assert events.count("tool:confirmation_required") == 1
    assert not await registry.has(local.item.id, "preview")
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(local.item.id)).status is TaskStatus.COMPLETED
        history = await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id)
        assert [message.content for message in history] == ["local", "Decision recorded"]


@pytest.mark.parametrize(
    "decisions, allowed_card",
    [
        (("deny", "deny"), None),
        (("allow_once", "deny"), "first"),
        (("deny", "allow_once", "deny"), "second"),
    ],
)
async def test_default_tool_step_processes_each_card_and_tool_once(local, decisions, allowed_card):
    registry = PendingApprovalRegistry()
    tools = ToolRegistry(build_default_pipeline(registry, SessionApprovalStore()))
    shell = AsyncMock(return_value=ToolResult(output="local preview"))
    lookup = AsyncMock(return_value=ToolResult(output="read locally"))
    tools.register(RegisteredTool(name="shell", description="", func=shell, policy=ToolPolicy()))
    tools.register(RegisteredTool(name="lookup", description="", func=lookup, policy=ToolPolicy()))
    card_ids = ["first", "second", "third"][:len(decisions)]
    calls = [
        {"name": "shell", "id": key, "args": {"command": f"echo preview > {key}.txt"}}
        for key in card_ids
    ]
    calls.insert(1, {"name": "lookup", "id": "read", "args": {}})
    graph, cfg, pause = await pause_default_tool_step(local, tools, calls)
    assert pause["__interrupt__"][0].value["toolCallId"] == "first"
    lookup.assert_awaited_once()
    await register_live_graph(local, graph, cfg)
    task_id = local.item.id
    async with approval_client(local, registry) as client:
        for i, (key, decision) in enumerate(zip(card_ids, decisions, strict=True)):
            reply = await client.post("approvals", json={"toolCallId": key, "decision": decision})
            assert reply.status_code == 200
            if handle := local.manager._running.get(task_id):
                await asyncio.wait_for(handle, 3)
            expected_calls = (
                [f"echo preview > {allowed_card}.txt"] if allowed_card in card_ids[:i + 1] else []
            )
            assert [call.args[0]["command"] for call in shell.await_args_list] == expected_calls
            lookup.assert_awaited_once()
            assert not await registry.has(task_id, key)
            if i + 1 < len(card_ids):
                next_card = card_ids[i + 1]
                async with local.sessions() as db:
                    assert (await SQLiteTaskRepository(db).get_by_id(task_id)).status is TaskStatus.RUNNING
                    assert await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id) == []
                persisted_graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
                pending = await persisted_graph.aget_state(config(local))
                assert [it.value["toolCallId"] for t in pending.tasks for it in t.interrupts] == [next_card]
                assert await registry.has(task_id, next_card)
    snapshot = await graph.aget_state(cfg)
    assert snapshot.next == ()
    results = snapshot.values["tool_results"]
    assert [results[key]["error"] for key in card_ids] == [
        None if key == allowed_card else "user_denied" for key in card_ids
    ]
    assert results["read"]["output"] == "read locally"
    for key in card_ids:
        assert not await registry.has(task_id, key)
    events = local.storage.read_events(local.directory)
    assert sorted(
        e["data"]["toolCallId"] for e in events if e["type"] == "tool:confirmation_required"
    ) == card_ids
    assert [e["type"] for e in events].count("task:completed") == 1
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(task_id)).status is TaskStatus.COMPLETED
        history = await SQLiteSessionMessageRepository(db).list_by_session(local.item.session_id)
        assert [message.content for message in history] == ["local", "Decision recorded"]


async def test_next_card_can_retry_after_the_previous_resumption_yields(local, monkeypatch):
    registry = PendingApprovalRegistry()
    offered, pause, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    task_id = local.item.id
    graph = StateGraph(LocalState)

    def first(state):
        return {"final_result": interrupt({"taskId": task_id, "toolCallId": "first"})}

    async def second(state):
        await registry.register(task_id, "second")
        offered.set()
        await pause.wait()
        return {"final_result": interrupt({"taskId": task_id, "toolCallId": "second"})}

    graph.add_sequence([first, second])
    graph.add_edge(START, "first")
    graph.add_edge("second", END)
    compiled = graph.compile(checkpointer=saver(local))
    cfg = config(local)
    await registry.register(task_id, "first")
    await compiled.ainvoke({"final_result": ""}, cfg)
    context = resumes.ResumeContext(compiled, cfg, task_id, local.item.session_id)
    await local.manager.register(task_id, context)
    register = local.manager.register

    async def notify_ready(*args):
        await register(*args)
        ready.set()

    monkeypatch.setattr(local.manager, "register", notify_ready)
    async with approval_client(local, registry) as client:
        payload = {"toolCallId": "second", "decision": "deny"}
        first_reply = await client.post("approvals", json={"toolCallId": "first", "decision": "deny"})
        assert first_reply.status_code == 200
        await asyncio.wait_for(offered.wait(), 3)
        try:
            early = await client.post("approvals", json=payload)
        finally:
            pause.set()
        await asyncio.wait_for(ready.wait(), 3)
        assert early.status_code == 404
        assert early.json()["detail"]["error"]["code"] == "NO_PENDING_GRAPH"
        assert (await client.post("approvals", json=payload)).status_code == 200
        await wait_for_completion(local)
        assert (await compiled.aget_state(cfg)).values["final_result"] == "deny"
        assert (await client.post("approvals", json=payload)).status_code == 404


async def test_immediate_approval_cannot_be_overwritten_by_initial_runner(local, monkeypatch):
    registry = PendingApprovalRegistry()
    task_id = local.item.id
    cfg = config(local)
    graph = approval_graph(task_id).compile(checkpointer=saver(local))
    await graph.ainvoke({"final_result": ""}, cfg)
    await registry.register(task_id, "expected")
    register = local.manager.register

    async with approval_client(local, registry) as client:
        async def approve_when_registered(*args):
            await register(*args)
            response = await client.post(
                "approvals", json={"toolCallId": "expected", "decision": "deny"}
            )
            assert response.status_code == 200
            await wait_for_completion(local)

        monkeypatch.setattr(local.manager, "register", approve_when_registered)
        await register_live_graph(local, graph, cfg)
    async with local.sessions() as db:
        task = await SQLiteTaskRepository(db).get_by_id(task_id)
        assert (task.status, task.result) == (TaskStatus.COMPLETED, "deny")
    await reconnect(local)
    assert [e["type"] for e in local.storage.read_events(local.directory)].count("task:completed") == 1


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


async def test_task_only_decision_waits_for_an_actual_interrupt(local):
    graph = AgentWorkflowBuilder.build_with_checkpointer(saver(local))
    cfg = config(local)
    await graph.aupdate_state(
        cfg, {"task_id": local.item.id, "messages": [], "current_turn": 0},
        as_node="context_compact",
    )
    path = local.directory / "checkpointer.json"
    before = path.read_bytes()
    async with local.sessions() as db:
        accepted = await local.manager.resume(
            local.item.id, "deny", local.storage, SQLiteTaskRepository(db),
        )
    await wait_for_completion(local)
    assert not accepted
    assert path.read_bytes() == before
    async with local.sessions() as db:
        assert (await SQLiteTaskRepository(db).get_by_id(local.item.id)).status is TaskStatus.RUNNING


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


async def test_cancel_before_the_resume_coroutine_starts_releases_its_slot(local):
    task_id = local.item.id
    cfg = config(local)
    graph = approval_graph("parent").compile(checkpointer=saver(local))
    await graph.ainvoke({"final_result": ""}, cfg)
    ctx = resumes.ResumeContext(graph, cfg, task_id, local.item.session_id)
    registry = PendingApprovalRegistry()
    await registry.register("parent", "expected", source_task_id=task_id)
    await local.manager.register(task_id, ctx)
    assert await local.manager.resume(
        task_id, "deny", approvals=registry, approval_stream="parent", tool_call_id="expected",
    )
    # Stay on this loop turn so the newly scheduled coroutine has not entered its finally block.
    await local.manager.cancel(ctx)
    assert ctx.finished.is_set()
    assert not await local.manager.owns(task_id)
    assert (await graph.aget_state(cfg)).next


@pytest.mark.parametrize("cancel", [False, True])
async def test_delegated_waiter_follows_a_replaced_context_until_terminal(local, cancel):
    task_id = local.item.id
    graph = approval_graph("parent").compile(checkpointer=saver(local))
    first, current = [resumes.ResumeContext(graph, config(local), task_id, "chat") for _ in range(2)]
    await local.manager.register(task_id, first)
    finished = first.finished
    await local.manager.register(task_id, current)
    await local.manager.remove(task_id, expected=first)
    assert not finished.is_set()
    assert await local.manager.get(task_id) is current
    if cancel:
        await local.manager.cancel(first)
    else:
        await local.manager.remove(task_id, expected=current)
    assert finished.is_set() and current.finished.is_set()
    assert not await local.manager.owns(task_id)


async def test_finishing_an_older_resume_does_not_retire_its_replacement_card(local):
    task_id = local.item.id
    cfg = config(local)
    graph = approval_graph("parent").compile(checkpointer=saver(local))
    await graph.ainvoke({"final_result": ""}, cfg)
    completing, release = asyncio.Event(), asyncio.Event()

    async def wait_before_completion(result):
        completing.set()
        await release.wait()

    first = resumes.ResumeContext(graph, cfg, task_id, "chat", on_complete=wait_before_completion)
    replacement = resumes.ResumeContext(graph, cfg, task_id, "chat")
    registry = PendingApprovalRegistry()
    await local.manager.register(task_id, first)
    await registry.register("parent", "expected", source_task_id=task_id)
    assert await local.manager.resume(
        task_id, "deny", approvals=registry, approval_stream="parent", tool_call_id="expected",
    )
    handle = local.manager._running[task_id]
    try:
        await asyncio.wait_for(completing.wait(), 3)
        await registry.register("parent", "next", source_task_id=task_id)
        await local.manager.register(task_id, replacement)
    finally:
        release.set()
        await asyncio.wait_for(handle, 3)
    assert await registry.resolve("parent", "next") == task_id
    assert await local.manager.get(task_id) is replacement
    assert not first.finished.is_set()
    await local.manager.remove(task_id, expected=replacement)
    assert first.finished.is_set()
