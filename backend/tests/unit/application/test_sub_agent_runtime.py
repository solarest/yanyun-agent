import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.agent_loop.stream_event import StreamEventService
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_file_storage import SessionFileStorage
from src.application.services.task_completion_service import TaskCompletionService
from src.application.tools.sub_agent_runtime import sub_agent_runtime_scope
from src.domain.agent import Agent
from src.domain.session import Session
from src.domain.task import TaskStatus
from src.domain.tools import ToolContext
from src.infrastructure.agent import SQLiteAgentRepository
from src.infrastructure.database import Base
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.infrastructure.tools.builtin.session_spawn import session_spawn
from src.presentation.dependencies import create_tool_registry


class LocalModel:
    def __init__(self):
        self.child_started = asyncio.Event()
        self.release_child = asyncio.Event()
        self.bound_tools = []

    def create_chat_model(self, model):
        return self

    def bind_tools(self, schemas):
        self.bound_tools.append({schema["function"]["name"] for schema in schemas})
        return self

    async def astream(self, messages, config):
        if config["metadata"]["task_id"].startswith("sub-"):
            self.child_started.set()
            await self.release_child.wait()
            yield AIMessageChunk(content="child answer")
        elif isinstance(messages[-1], ToolMessage):
            yield AIMessageChunk(content="parent answer")
        else:
            yield AIMessageChunk(content="", tool_calls=[{
                "id": "call", "name": "session_spawn",
                "args": {"description": "answer locally", "tools": ["file_read"]},
            }])


@pytest.fixture
def approvals(monkeypatch):
    from src.infrastructure.tools.confirmation import store

    registry = store.PendingApprovalRegistry()
    monkeypatch.setattr(store, "_default_registry", registry)
    monkeypatch.setattr(store, "_default_session_store", store.SessionApprovalStore())
    return registry


@pytest.fixture
async def parent_runtime(tmp_path, request, approvals):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            agents = SQLiteAgentRepository(db)
            chats = SQLiteSessionRepository(db)
            tasks = SQLiteTaskRepository(db)
            messages = SQLiteSessionMessageRepository(db)
            await agents.add(Agent(id="agent", name="Agent"))
            await chats.add(Session(id="chat", agent_id="agent"))
            storage = SessionFileStorage(tmp_path / "sessions")
            events = StreamEventService(storage)
            tools = create_tool_registry()
            llm = LocalModel()
            calls = []

            @asynccontextmanager
            async def observe_scope(parent, tasks):
                calls.append((parent, tasks))
                async with sub_agent_runtime_scope(parent, tasks) as child:
                    yield child

            injected = getattr(request, "param", False)
            runner = AgentLoopRunner(
                agents, llm, None, messages, None, tasks, chats, events, tools, None,
                TaskCompletionService(messages, tasks, chats, file_storage=storage), file_storage=storage,
                sub_agent_runtime_scope=observe_scope if injected else None,
            )
            parent = SendMessageUseCase(
                chats, messages, tasks, events, tools, loop_runner=runner, running_tasks={},
                default_model="parent-model", file_storage=storage,
            )
            yield parent, llm, storage, engine, calls if injected else None
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("parent_runtime", "cancel"), [(False, False), (False, True), (True, False)],
    indirect=["parent_runtime"], ids=["complete", "cancel", "injected"],
)
async def test_manual_sqlite_parent_spawns_an_isolated_child(parent_runtime, tmp_path, cancel):
    parent, llm, storage, engine, scope_calls = parent_runtime
    # Verify the session binding before any child task can write.
    async with sub_agent_runtime_scope(parent, parent.task_repo) as (child, child_tasks):
        assert child_tasks.session.bind is engine
        assert child_tasks.session is not parent.task_repo.session
        assert child.task_repo is child_tasks
        assert child.session_repo.session is child.message_repo.session is child_tasks.session
        assert child.running_tasks is parent.running_tasks
        assert child.default_model == "gpt-4"
        assert child.loop_runner._context._default_model == "parent-model"
        async with sub_agent_runtime_scope(parent, parent.task_repo) as (_, second_tasks):
            assert second_tasks.session is not child_tasks.session
    result = await parent.execute("agent", "chat", "run a child", workspace=str(tmp_path))
    handle = result["asyncio_task"]
    try:
        await asyncio.wait_for(llm.child_started.wait(), timeout=5)
        child_id, = (key for key in parent.running_tasks if key != result["task_id"])
        assert {"file_read"} in llm.bound_tools
        if cancel:
            parent.running_tasks[result["task_id"]].cancel()
        else:
            llm.release_child.set()
        await asyncio.wait_for(handle, timeout=5)
    finally:
        llm.release_child.set()
        if not handle.done():
            handle.cancel()
            await handle
    assert not parent.running_tasks
    if scope_calls is not None:
        assert scope_calls == [(parent, parent.task_repo)]
    terminal = TaskStatus.CANCELLED if cancel else TaskStatus.COMPLETED
    assert (await parent.task_repo.get_by_id(child_id)).status == terminal
    assert (await parent.task_repo.get_by_id(result["task_id"])).status == terminal
    root = storage.base_path / "chat" / result["task_id"]
    assert (root / "sub_agents" / child_id / "resume_meta.json").is_file()
    assert json.loads((root / "resume_meta.json").read_text())["model"] == "parent-model"


async def test_non_sqlite_scope_uses_supplied_dependencies():
    parent, tasks = object(), object()
    async with sub_agent_runtime_scope(parent, tasks) as runtime:
        assert runtime == (parent, tasks)


async def test_http_composition_and_incomplete_manual_parent(parent_runtime, monkeypatch):
    from src.infrastructure.database import session
    from src.presentation import dependencies

    manual, llm, _, engine, _ = parent_runtime
    monkeypatch.setattr(session, "async_engine", engine)
    monkeypatch.setattr(dependencies, "get_llm_provider", lambda: llm)
    monkeypatch.setattr(dependencies, "get_llm_settings", lambda: SimpleNamespace(default_model="web"))
    state = SimpleNamespace(event_service=manual.event_emitter, running_tasks={})
    root = dependencies.get_send_message_use_case(SimpleNamespace(app=SimpleNamespace(state=state)))
    try:
        assert root.default_model == "web"
        assert root.running_tasks is state.running_tasks
        async with sub_agent_runtime_scope(root, root.task_repo) as (child, tasks):
            assert tasks.session.bind is engine
            assert tasks.session is not root.task_repo.session
            assert child.loop_runner.llm_provider is llm
            assert child.tool_registry is root.tool_registry
        incomplete = SendMessageUseCase(root.session_repo, root.message_repo, root.task_repo)
        async with sub_agent_runtime_scope(incomplete, root.task_repo) as supplied:
            assert supplied == (incomplete, root.task_repo)
    finally:
        await root.task_repo.session.close()


@pytest.mark.parametrize("missing, error", [
    ("sub_agent_runtime_scope", "missing_runtime_scope"), ("event_emitter", "missing_event_emitter"),
])
async def test_spawn_reports_which_dependency_is_missing(missing, error):
    extra = {
        "send_message_use_case": object(), "task_repo": object(),
        "sub_agent_runtime_scope": sub_agent_runtime_scope, "event_emitter": object(),
    }
    extra.pop(missing)
    result = await session_spawn._registered_tool.func(
        {"description": "local task"}, ToolContext(task_id="parent", extra=extra),
    )
    assert not result.success
    assert result.error == error


@pytest.mark.parametrize("mode", ["single", "siblings", "parent_card", "cancel", "team", "team_error"])
async def test_live_confirmation_returns_to_its_delegated_task(
    parent_runtime, approvals, tmp_path, monkeypatch, mode,
):
    import httpx
    from fastapi import FastAPI
    from unittest.mock import AsyncMock

    from src.domain.tools import RegisteredTool, ToolPolicy
    from src.infrastructure.agent import graph_resume_manager as resumes
    from src.infrastructure.database import session as database
    from src.infrastructure.llm import llm_provider_impl
    from src.infrastructure.tools.register import decorator
    from src.presentation import dependencies
    from src.presentation.routes import tasks

    parent, llm, _, engine, _ = parent_runtime
    is_team = mode.startswith("team")
    if mode == "team_error":
        update = SQLiteTaskRepository.update

        async def fail_interrupt_update(repo, task):
            if task.id.startswith("team-sub-") and task.status is TaskStatus.RUNNING:
                raise OSError("could not persist pause")
            return await update(repo, task)

        monkeypatch.setattr(SQLiteTaskRepository, "update", fail_interrupt_update)
    manager = resumes.GraphResumeManager()
    monkeypatch.setattr(resumes, "_default_resume_manager", manager)
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.setattr(llm_provider_impl, "LLMProviderImpl", lambda: llm)
    note = AsyncMock()
    shell = RegisteredTool(name="shell", description="Local preview", func=note, policy=ToolPolicy())
    parent.tool_registry.register(shell)
    monkeypatch.setattr(decorator, "get_collected_tools", lambda: [shell])
    results = {}
    note_call = {"name": "shell", "id": "write-note", "args": {"command": "echo preview > note.txt"}}

    async def responses(messages, config):
        task_id = config["metadata"]["task_id"]
        if isinstance(messages[-1], ToolMessage):
            results[task_id] = [msg.content for msg in messages if isinstance(msg, ToolMessage)]
            if (mode == "parent_card" and not task_id.startswith("sub-")
                    and messages[-1].tool_call_id != "write-note"):
                yield AIMessageChunk(content="", tool_calls=[note_call])
            else:
                yield AIMessageChunk(content=f"Finished {task_id}")
        elif task_id.startswith(("sub-", "team-sub-")):
            yield AIMessageChunk(content="", tool_calls=[note_call])
        elif is_team:
            yield AIMessageChunk(content="", tool_calls=[{
                "name": "assign_team_task", "id": "assignment",
                "args": {"agent_id": "agent", "task_description": "Preview note"},
            }])
        else:
            yield AIMessageChunk(content="", tool_calls=[
                {"name": "session_spawn", "id": f"spawn-{i}",
                 "args": {"description": f"Preview note {i}", "tools": ["shell"]}}
                for i in range(2 if mode == "siblings" else 1)
            ])

    monkeypatch.setattr(llm, "astream", responses)
    events = []
    save_event = parent.event_emitter._save_event

    def record(task_id, event):
        events.append(event)
        save_event(task_id, event)

    monkeypatch.setattr(parent.event_emitter, "_save_event", record)
    app = FastAPI()
    app.include_router(tasks.router)
    app.state.event_service = parent.event_emitter
    app.state.running_tasks = parent.running_tasks
    app.dependency_overrides[dependencies.get_pending_approval_registry] = lambda: approvals
    team = dict(team_mode=True, team_role="leader", team_id="local", team_message_bus=AsyncMock())
    result = await parent.execute("agent", "chat", "Review notes", workspace=str(tmp_path),
                                  **(team if is_team else {}))
    parent_id, handle = result["task_id"], result["asyncio_task"]

    def data(name):
        return [event.data for event in events if event.event_type == name]

    try:
        count = 2 if mode == "siblings" else 1
        async with asyncio.timeout(5):
            while len(cards := data("tool:confirmation_required")) != count:
                await asyncio.sleep(.005)
            children = [card.get("sub_task_id") or card["taskId"] for card in cards]
            if mode == "team_error":
                await handle
                child, = children
                assert not await manager.owns(child)
                assert not await approvals.has(child, "write-note")
                assert (await parent.task_repo.get_by_id(child)).status == TaskStatus.FAILED
                report, = data("team:task:reported")
                assert (report["task_id"], report["status"]) == (child, "failed")
                note.assert_not_awaited()
                return
            for child in children:
                while not (ctx := await manager.get(child)):
                    await asyncio.sleep(.005)
                assert ctx.config["configurable"]["thread_id"] == child
                state = await ctx.graph.aget_state(ctx.config)
                paused, = [item.value for task in state.tasks for item in task.interrupts]
                assert paused["taskId"] == (child if is_team else parent_id)
                assert paused["toolCallId"] == "write-note"

        if is_team:
            assignment, = data("team:task:assigned")
            assert (assignment["taskId"], assignment["task_id"]) == (parent_id, children[0])
            assert "sub_task_id" not in cards[0]
        else:
            assert all(card["taskId"] == parent_id for card in cards)
            assert len(set(children)) == count

        if mode == "cancel":
            handle.cancel()
            await asyncio.wait_for(handle, 5)
            assert (await parent.task_repo.get_by_id(parent_id)).status == TaskStatus.CANCELLED
            assert (await parent.task_repo.get_by_id(children[0])).status == TaskStatus.CANCELLED
            assert not await manager.owns(children[0])
            assert not await approvals.has(parent_id, "write-note")
            note.assert_not_awaited()
            return

        payload = {"toolCallId": "write-note", "decision": "deny"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for i, card in enumerate(cards):
                url = f"/api/tasks/{card['taskId']}/approvals"
                if mode == "siblings":
                    assert (await client.post(url, json=payload)).status_code == 404
                assert not data("sub_agent:failed")
                assert not data("team:task:reported")
                assert (await parent.task_repo.get_by_id(parent_id)).status == TaskStatus.RUNNING
                child = children[i]
                assert (await parent.task_repo.get_by_id(child)).status == TaskStatus.RUNNING
                body = {**payload, "sub_task_id": child} if mode == "siblings" else payload
                reply = await client.post(url, json=body)
                assert reply.status_code == 200, reply.text
                async with asyncio.timeout(5):
                    while await manager.owns(child):
                        await asyncio.sleep(.005)
                repeated = {**body, "sub_task_id": child} if mode == "parent_card" else body
                assert (await client.post(url, json=repeated)).status_code == 404
                assert (await parent.task_repo.get_by_id(child)).status == TaskStatus.COMPLETED
            await asyncio.wait_for(handle, 5)
            if mode == "parent_card":
                # The parent now issues its own card with the child's completed call ID.
                card = data("tool:confirmation_required")[-1]
                assert card["taskId"] == parent_id and "sub_task_id" not in card
                assert await manager.get(parent_id)
                assert (await client.post(url, json=payload)).status_code == 404
                assert (await client.post(url, json={**payload, "sub_task_id": parent_id})).status_code == 200
                async with asyncio.timeout(5):
                    while await manager.owns(parent_id):
                        await asyncio.sleep(.005)

        assert (await parent.task_repo.get_by_id(parent_id)).status == TaskStatus.COMPLETED
        assert len(data("tool:confirmation_required")) == count + (mode == "parent_card")
        assert all(any("拒绝" in message for message in results[child]) for child in children)
        assert all(any(f"Finished {child}" in message for message in results[parent_id]) for child in children)
        if is_team:
            report, = data("team:task:reported")
            assert (report["taskId"], report["status"], report["result"]) == (
                parent_id, "completed", f"Finished {children[0]}",
            )
        else:
            assert {event["sub_task_id"] for event in data("sub_agent:completed")} == set(children)
            assert not data("sub_agent:failed")
        note.assert_not_awaited()
    finally:
        if not handle.done():
            handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)
