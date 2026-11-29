"""Request and background SQLite sessions used by the actual chat and team HTTP routes."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessageChunk, ToolMessage
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.services.agent_loop_runner import AgentLoopRunner
from src.application.services.session_title_generator import SessionTitleGenerator
from src.application.team.execution import TeamExecutionUseCase
from src.domain.agent import Agent
from src.domain.session import Session
from src.domain.task import Task, TaskStatus
from src.domain.team.entity import Team
from src.domain.team.member import TeamMember
from src.domain.team.values import TeamRole
from src.domain.tools import RegisteredTool
from src.infrastructure.agent import SQLiteAgentRepository, graph_resume_manager
from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder
from src.infrastructure.database import Base, session as database
from src.infrastructure.repositories import message_repositories
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.infrastructure.repositories.sqlite_team_repo import SQLiteTeamRepository
from src.infrastructure.tools.builtin.session_spawn import session_spawn
from src.infrastructure.tools.confirmation import store
from src.infrastructure.tools.confirmation.pipeline import build_default_pipeline
from src.infrastructure.tools.register.registry import ToolRegistry
from src.presentation import dependencies
from src.presentation.routes import sessions as chat_routes
from src.presentation.routes import tasks as task_routes
from src.presentation.routes import teams as team_routes


class OfflineModel:
    def __init__(self):
        self.run_started = asyncio.Event()
        self.release_run = asyncio.Event()
        self.release_title = asyncio.Event()
        self.ask = False
        self.fail_setup = False

    def create_chat_model(self, model=None, **kwargs):
        if self.fail_setup and model:
            raise ValueError("offline model setup failed")
        return self

    def bind_tools(self, schemas):
        return self

    async def astream(self, messages, **kwargs):
        self.run_started.set()
        await self.release_run.wait()
        if self.ask and not isinstance(messages[-1], ToolMessage):
            yield AIMessageChunk(content="", tool_calls=[{
                "id": "preview", "name": "shell", "args": {"command": "echo preview > note.txt"},
            }])
        else:
            yield AIMessageChunk(content="Local answer")

    async def ainvoke(self, prompt, **kwargs):
        await self.release_title.wait()
        return SimpleNamespace(content="Local title")


@dataclass
class Runtime:
    app: FastAPI
    client: httpx.AsyncClient
    workspace: Path
    engine: AsyncEngine
    sessions: async_sessionmaker
    model: OfflineModel
    shell: AsyncMock
    manager: graph_resume_manager.GraphResumeManager
    jobs: dict[str, asyncio.Queue]
    gc_reclaimed: list

    async def start(self, kind):
        if kind == "team":
            path = "/api/teams/team/execute"
            payload = {"goal": "Local goal", "workspace": str(self.workspace)}
            id_field = "execution_id"
        else:
            path = "/api/agents/lead/sessions/chat/messages"
            payload = {"content": "Local question", "workspace": str(self.workspace)}
            id_field = "task_id"
        response = await self.client.post(path, json=payload)
        assert response.status_code == 202, response.text
        return response.json()[id_field], await self.jobs[kind].get()

    async def finish_title(self):
        self.model.release_title.set()
        title_job = await self.jobs["title"].get()
        await title_job

    async def read_task(self, task_id):
        async with self.sessions() as reader:
            return await SQLiteTaskRepository(reader).get_by_id(task_id)

    def assert_released(self):
        assert self.engine.pool.checkedout() == 0
        assert not self.gc_reclaimed


def observe_job(monkeypatch, owner, method):
    # Await the outer asyncio.Task so the check includes scope teardown.
    jobs = asyncio.Queue()
    original = getattr(owner, method)

    async def observed(self, *args, **kwargs):
        jobs.put_nowait(asyncio.current_task())
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, observed)
    return jobs


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False, close_resets_only=False)
    monkeypatch.setattr(database, "async_engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(message_repositories, "AsyncSessionLocal", sessions)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        agents, teams = SQLiteAgentRepository(db), SQLiteTeamRepository(db)
        await agents.add(Agent(id="lead", name="Lead"))
        await agents.add(Agent(id="member", name="Member"))
        await teams.add(Team(id="team", name="Team", leader_id="lead"))
        for agent_id, role in [("lead", TeamRole.LEADER), ("member", TeamRole.MEMBER)]:
            await teams.add_member(TeamMember(team_id="team", agent_id=agent_id, role=role))
        await SQLiteSessionRepository(db).add(Session(id="chat", agent_id="lead"))

    model = OfflineModel()
    monkeypatch.setattr(dependencies, "get_llm_provider", lambda: model)
    monkeypatch.setattr(dependencies, "get_llm_settings", lambda: SimpleNamespace(default_model="offline"))
    manager = graph_resume_manager.GraphResumeManager()
    approvals = store.PendingApprovalRegistry()
    monkeypatch.setattr(graph_resume_manager, "_default_resume_manager", manager)
    monkeypatch.setattr(store, "_default_registry", approvals)
    shell = AsyncMock()
    tools = ToolRegistry(build_default_pipeline(approvals, store.SessionApprovalStore()))
    tools.register(RegisteredTool(name="shell", description="Local preview", func=shell))
    monkeypatch.setattr(dependencies, "create_tool_registry", lambda: tools)
    AgentWorkflowBuilder.reset()

    jobs = {
        "chat": observe_job(monkeypatch, AgentLoopRunner, "run"),
        "title": observe_job(monkeypatch, SessionTitleGenerator, "generate"),
        "team": observe_job(monkeypatch, TeamExecutionUseCase, "execute"),
    }
    gc_reclaimed = []

    @event.listens_for(engine.sync_engine, "reset")
    def record_reset(connection, record, state):
        if not state.asyncio_safe:
            gc_reclaimed.append(record)

    app = FastAPI()
    for router in (chat_routes.router, team_routes.router, task_routes.router):
        app.include_router(router)
    app.state.event_service = dependencies.get_event_service()
    app.state.running_tasks = {}
    app.dependency_overrides[dependencies.get_pending_approval_registry] = lambda: approvals
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield Runtime(app, client, tmp_path, engine, sessions, model, shell, manager, jobs, gc_reclaimed)
    finally:
        model.release_run.set()
        model.release_title.set()
        AgentWorkflowBuilder.reset()
        await engine.dispose()


@pytest.mark.parametrize("kind", ["chat", "team"])
@pytest.mark.parametrize("cancel", [False, True], ids=["complete", "cancel"])
async def test_accepted_work_releases_database_after_completion_or_cancellation(runtime, kind, cancel):
    async with asyncio.timeout(5):
        task_id, handle = await runtime.start(kind)
        await runtime.model.run_started.wait()
        assert not handle.done()
        runtime.assert_released()
        if kind == "chat":
            assert runtime.app.state.running_tasks[task_id] is handle
        if cancel and kind == "chat":
            cancelled = await runtime.client.post(f"/api/tasks/{task_id}/cancel")
            assert cancelled.status_code == 200, cancelled.text
        elif cancel:
            handle.cancel()
        else:
            runtime.model.release_run.set()
        await handle
        if kind == "chat":
            # The title starts before the graph, and finishes after its session has closed.
            await runtime.finish_title()
        task = await runtime.read_task(task_id)
        assert task.status is (TaskStatus.CANCELLED if cancel else TaskStatus.COMPLETED)
        if kind == "chat":
            async with runtime.sessions() as reader:
                chat = await SQLiteSessionRepository(reader).get_by_id("chat")
                assert chat.title == "Local title"
        runtime.assert_released()


@pytest.mark.parametrize("kind", ["chat", "team"])
async def test_setup_error_after_reading_history_releases_the_database(runtime, kind):
    runtime.model.fail_setup = True
    async with asyncio.timeout(5):
        _, handle = await runtime.start(kind)
        with pytest.raises(ValueError, match="offline model setup failed"):
            await handle
        if kind == "chat":
            await runtime.finish_title()
        runtime.assert_released()


async def test_pending_chat_approval_keeps_no_connection_and_resumes_after_its_owner_exits(runtime):
    runtime.model.ask = True
    runtime.model.release_run.set()
    async with asyncio.timeout(5):
        task_id, handle = await runtime.start("chat")
        await handle
        await runtime.finish_title()
        ctx = await runtime.manager.get(task_id)
        assert ctx is not None
        assert task_id not in runtime.app.state.running_tasks
        runtime.assert_released()

        decision = await runtime.client.post(f"/api/tasks/{task_id}/approvals", json={
            "toolCallId": "preview", "decision": "deny",
        })
        assert decision.status_code == 200, decision.text
        await ctx.finished.wait()
        task = await runtime.read_task(task_id)
        assert (task.status, task.result) == (TaskStatus.COMPLETED, "Local answer")
        runtime.shell.assert_not_awaited()
        runtime.assert_released()


@pytest.mark.parametrize("cancel", [False, True], ids=["deny", "cancel"])
async def test_chat_delegated_approval_releases_both_connections(runtime, monkeypatch, cancel):
    dependencies.create_tool_registry().register(session_spawn._registered_tool)
    registered = asyncio.Queue()
    register = runtime.manager.register

    async def register_checkpoint(task_id, ctx):
        await register(task_id, ctx)
        registered.put_nowait(task_id)

    async def responses(messages, config, **kwargs):
        task_id = config["metadata"]["task_id"]
        if isinstance(messages[-1], ToolMessage):
            yield AIMessageChunk(content="Finished")
        elif task_id.startswith("sub-"):
            yield AIMessageChunk(content="", tool_calls=[{
                "name": "shell", "id": "preview", "args": {"command": "echo preview > note.txt"},
            }])
        else:
            yield AIMessageChunk(content="", tool_calls=[{
                "name": "session_spawn", "id": "assign",
                "args": {"description": "Preview", "tools": ["shell"]},
            }])

    monkeypatch.setattr(runtime.manager, "register", register_checkpoint)
    monkeypatch.setattr(runtime.model, "astream", responses)
    async with asyncio.timeout(5):
        parent, handle = await runtime.start("chat")
        await runtime.finish_title()
        child = await registered.get()
        assert child in runtime.app.state.running_tasks and parent in runtime.app.state.running_tasks
        try:
            runtime.assert_released()
            if cancel:
                response = await runtime.client.post(f"/api/tasks/{parent}/cancel")
            else:
                response = await runtime.client.post(f"/api/tasks/{parent}/approvals", json={
                    "toolCallId": "preview", "decision": "deny", "sub_task_id": child,
                })
            assert response.status_code == 200, response.text
            await handle
            status = TaskStatus.CANCELLED if cancel else TaskStatus.COMPLETED
            assert (await runtime.read_task(parent)).status is status
            assert (await runtime.read_task(child)).status is status
        finally:
            if not handle.done():
                handle.cancel()
                await handle
        runtime.shell.assert_not_awaited()
        runtime.assert_released()


async def test_manually_constructed_runner_preserves_caller_transaction(runtime):
    async with runtime.sessions() as owner:
        repos = message_repositories.sqlite_message_repositories(owner)
        worker = SendMessageUseCase.from_repositories(
            repos, llm_provider=runtime.model, event_emitter=runtime.app.state.event_service,
            tool_registry=dependencies.create_tool_registry(), running_tasks={},
            default_model="offline",
        )
        task = await repos.tasks.add(Task(message="manual", session_id="chat", agent_id="lead",
                                          status=TaskStatus.RUNNING))
        async with asyncio.timeout(5):
            handle = asyncio.create_task(worker.loop_runner.run(
                agent_id="lead", session_id="chat", task=task, content="manual",
                model="offline", max_turns=4, workspace=str(runtime.workspace),
                persist_session_messages=False,
            ))
            try:
                await runtime.model.run_started.wait()
                assert owner.in_transaction()
                assert runtime.engine.pool.checkedout() == 1
            finally:
                runtime.model.release_run.set()
                await handle
        assert (await repos.tasks.get_by_id(task.id)).status is TaskStatus.COMPLETED
    runtime.assert_released()
