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
async def parent_runtime(tmp_path, request):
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
