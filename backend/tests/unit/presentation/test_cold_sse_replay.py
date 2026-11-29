import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.application.services.session_file_storage import SessionFileStorage
from src.domain.session.entity import Session
from src.domain.session.message import SessionMessage
from src.domain.task.entity import Task, TaskStatus
from src.infrastructure.database import session as database
from src.infrastructure.database.models.agent_model import (
    SessionMessageModel,
    SessionModel,
    TaskModel,
)
from src.infrastructure.repositories.sqlite_session_message_repo import (
    SQLiteSessionMessageRepository,
)
from src.infrastructure.repositories.sqlite_session_repo import SQLiteSessionRepository
from src.infrastructure.repositories.sqlite_task_repo import SQLiteTaskRepository
from src.presentation import dependencies
from src.presentation.dependencies import get_event_service
from src.presentation.routes import sessions as session_routes
from src.presentation.routes import sse_stream, teams


@pytest.fixture
async def disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tasks.db'}")
    try:
        async with engine.begin() as conn:
            for model in (TaskModel, SessionModel, SessionMessageModel):
                await conn.run_sync(model.__table__.create)
        sessions = async_sessionmaker(engine)
        monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
        yield SessionFileStorage(), sessions
    finally:
        await engine.dispose()


async def task(sessions, task_id, status):
    async with sessions() as db:
        return await SQLiteTaskRepository(db).add(
            Task(
                id=task_id,
                message="local fixture",
                agent_id="agent",
                session_id="session",
                status=status,
            )
        )


def history(directory):
    # Historical files used by previous releases, including hyphenated wire names.
    records = [
        {"seq": seq, "type": kind, "data": {"n": seq}, "timestamp": "2026-04-12T12:00:00Z"}
        for seq, kind in [(1, "task-started"), (7, "llm:chunk"), (4, "phase:changed")]
    ]
    (directory / "events.jsonl").write_text("".join(json.dumps(item) + "\n" for item in records))


def app_with(service):
    app = FastAPI()
    app.include_router(sse_stream.router)
    app.state.event_service = service
    app.state.running_tasks = {}
    return app


@asynccontextmanager
async def subscription(app, task_id, cursor=None, *, disconnect_received=None):
    """Run the HTTP ASGI endpoint and read individual SSE frames up to client disconnect."""
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    await incoming.put({"type": "http.request", "body": b"", "more_body": False})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/tasks/{task_id}/stream",
        "query_string": b"",
        "headers": [(b"last-event-id", str(cursor).encode())] if cursor is not None else [],
    }
    async def receive():
        message = await incoming.get()
        if message["type"] == "http.disconnect" and disconnect_received is not None:
            disconnect_received.set()
        return message

    connection = asyncio.create_task(app(scope, receive, outgoing.put))

    async def read():
        chunk = await asyncio.wait_for(outgoing.get(), 2)
        assert chunk["type"] == "http.response.body"
        return chunk["body"].decode()

    try:
        start = await asyncio.wait_for(outgoing.get(), 2)
        assert start["status"] == 200
        assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
        yield read
    finally:
        await incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(connection, 2)


def frame(raw):
    return json.loads(next(line[6:] for line in raw.splitlines() if line.startswith("data: ")))


async def test_first_emit_after_restart_continues_after_largest_disk_sequence(disk):
    storage, sessions = disk
    item = await task(sessions, "thread", TaskStatus.RUNNING)
    folder = storage.create_task_dir(item.session_id, item.id)
    history(folder)
    cold = get_event_service()
    await asyncio.gather(*(cold.emit(item.id, "tool:result", {"n": n}) for n in range(3)))
    assert [row["seq"] for row in storage.read_events(folder)] == [1, 7, 4, 8, 9, 10]
    assert [json.loads(row)["id"] for row in await cold.get_events_after(item.id, "7")] == [
        "8",
        "9",
        "10",
    ]


@pytest.mark.parametrize("nested", [False, True])
async def test_completed_history_replays_in_order_then_client_disconnects(disk, nested):
    storage, sessions = disk
    item = await task(sessions, "historical", TaskStatus.COMPLETED)
    if nested:
        parent = storage.create_task_dir(item.session_id, "parent")
        child = storage.create_sub_agent_dir(parent, "child")
        folder = storage.create_sub_agent_dir(child, item.id)
    else:
        folder = storage.create_task_dir(item.session_id, item.id)
    history(folder)
    app = app_with(get_event_service())
    async with subscription(app, item.id) as read:
        blocks = [await read() for _ in range(3)]
        assert "event: task-started" in blocks[0]
        assert [frame(block)["id"] for block in blocks] == ["1", "4", "7"]
    async with subscription(app, item.id, 4) as read:
        partial = await read()
    assert frame(partial) == {
        "id": "7",
        "event_type": "llm:chunk",
        "data": {"n": 7},
        "timestamp": "2026-04-12T12:00:00Z",
    }


@pytest.mark.parametrize("lookup", ["replay", "checkpoint"])
async def test_sse_disconnect_returns_an_inflight_task_read(disk, monkeypatch, lookup):
    storage, sessions = disk
    engine = sessions.kw["bind"]
    item = await task(sessions, "disconnect", TaskStatus.RUNNING)
    events = get_event_service()
    if lookup == "checkpoint":
        # A warm event path skips the replay lookup and reaches checkpoint recovery.
        events.set_task_dir(item.id, storage.create_task_dir(item.session_id, item.id))
        await events.emit(item.id, "task:started", {})

    fetched, disconnected, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read = SQLiteTaskRepository.get_by_id

    async def read_across_disconnect(repo, task_id):
        result = await read(repo, task_id)
        fetched.set()
        await disconnected.wait()
        # StreamingResponse cancels the sender as it consumes http.disconnect.
        await asyncio.sleep(0)
        returned.set()
        return result

    monkeypatch.setattr(SQLiteTaskRepository, "get_by_id", read_across_disconnect)
    app = app_with(events)
    async with subscription(app, item.id, disconnect_received=disconnected) as read_frame:
        if lookup == "checkpoint":
            assert frame(await read_frame())["event_type"] == "task:started"
        await asyncio.wait_for(fetched.wait(), 2)
        assert engine.pool.checkedout() == 1

    assert returned.is_set()
    assert engine.pool.checkedout() == 0
    assert item.id not in app.state.running_tasks
    assert item.id not in events._subscribers


async def test_missing_task_or_history_never_creates_a_directory(disk):
    storage, sessions = disk
    await task(sessions, "missing-files", TaskStatus.COMPLETED)
    unrelated = storage.create_task_dir("other-session", "missing-files")
    history(unrelated)
    before = set(storage.base_path.rglob("*"))
    app = app_with(get_event_service())
    for task_id in ["missing-row", "missing-files"]:
        async with subscription(app, task_id) as read:
            await app.state.event_service.emit(task_id, "tool:result", {"fresh": True})
            assert frame(await read())["data"] == {"fresh": True, "taskId": task_id}
    assert set(storage.base_path.rglob("*")) == before


async def test_two_live_tabs_do_not_restart_the_registered_execution(disk, monkeypatch):
    storage, sessions = disk
    item = await task(sessions, "thread", TaskStatus.RUNNING)
    folder = storage.create_task_dir(item.session_id, item.id)
    service = get_event_service()
    service.set_task_dir(item.id, folder)
    await service.emit(item.id, "task:started", {})
    app = app_with(service)
    run = asyncio.create_task(asyncio.Event().wait())
    app.state.running_tasks[item.id] = run
    resume = AsyncMock()
    monkeypatch.setattr(sse_stream, "_try_resume_task", resume)
    try:
        async with subscription(app, item.id, 1) as first, subscription(app, item.id, 1) as second:
            await service.emit(item.id, "tool:result", {"result": "ok"})
            received = await asyncio.gather(first(), second())
            assert [frame(chunk)["id"] for chunk in received] == ["2", "2"]
            resume.assert_not_awaited()
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_legacy_session_without_jsonl_can_read_sqlite_messages(disk):
    storage, sessions = disk
    item = await task(sessions, "legacy", TaskStatus.COMPLETED)
    async with sessions() as db:
        await SQLiteSessionRepository(db).add(
            Session(id="session", agent_id="agent", title="History")
        )
        await SQLiteSessionMessageRepository(db).add(
            SessionMessage(session_id="session", task_id=item.id, content="retained history")
        )
    app = app_with(get_event_service())
    app.include_router(session_routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        detail = await client.get("/api/agents/agent/sessions/session")
        active = await client.get("/api/agents/agent/sessions/session/active-tasks")
    assert detail.status_code == active.status_code == 200
    assert [message["content"] for message in detail.json()["messages"]] == ["retained history"]
    assert active.json()["tasks"] == []
    assert not storage.base_path.exists()


async def test_event_arriving_during_replay_is_delivered_once(disk, monkeypatch):
    storage, sessions = disk
    item = await task(sessions, "thread", TaskStatus.RUNNING)
    folder = storage.create_task_dir(item.session_id, item.id)
    history(folder)
    service = get_event_service()
    app = app_with(service)
    replay = service.get_events_after

    async def replay_during_emit(task_id, last_id):
        assert service._subscribers[task_id]
        await service.emit(task_id, "tool:result", {"when": "replay"})
        return await replay(task_id, last_id)

    monkeypatch.setattr(service, "get_events_after", replay_during_emit)
    async with subscription(app, item.id, 7) as read:
        assert frame(await read())["id"] == "8"
        await service.emit(item.id, "tool:result", {"when": "live"})
        assert frame(await read())["id"] == "9"


async def test_team_leader_can_subscribe_immediately_after_accepted(disk, monkeypatch):
    storage, sessions = disk
    app = app_with(get_event_service())
    app.include_router(teams.router)
    management = AsyncMock()
    management.get_by_id.return_value = SimpleNamespace(name="Test team")
    app.dependency_overrides[dependencies.get_team_management_use_case] = lambda: management
    begin, finished = asyncio.Event(), asyncio.Event()

    async def execute(*, execution_id, **kwargs):
        await begin.wait()
        await task(sessions, execution_id, TaskStatus.RUNNING)
        await app.state.event_service.emit(execution_id, "team:execution:started", {})
        finished.set()

    monkeypatch.setattr(
        dependencies,
        "get_team_execution_use_case",
        lambda request, db, **kwargs: SimpleNamespace(execute=execute),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        accepted = await client.post("/api/teams/team/execute", json={"goal": "local"})
    assert accepted.status_code == 202
    task_id = accepted.json()["execution_id"]
    async with subscription(app, task_id) as read:
        begin.set()
        assert frame(await read())["event_type"] == "team:execution:started"
    await asyncio.wait_for(finished.wait(), 2)
    assert not storage.base_path.exists()


async def test_announced_team_member_can_subscribe_before_its_row_exists(disk, monkeypatch):
    from src.application.services.agent_loop_runner import AgentLoopRunner
    from src.domain.entities.tool import ToolContext
    from src.infrastructure.tools.builtin.team_tools import assign_team_task

    storage, sessions = disk
    service = get_event_service()
    app = app_with(service)
    announced, begin = asyncio.Queue(), asyncio.Event()
    monkeypatch.setattr(database, "async_engine", sessions.kw["bind"])

    async def emit(task_id, kind, payload):
        if kind == "team:task:assigned":
            await announced.put(payload["task_id"])
            await begin.wait()
        else:
            await service.emit(task_id, kind, payload)

    async def run(self, *, task, **kwargs):
        await emit(task.id, "task:started", {"member": True})
        task.complete("local result")
        async with sessions() as db:
            await SQLiteTaskRepository(db).update(task)

    monkeypatch.setattr(AgentLoopRunner, "run", run)
    context = ToolContext(
        task_id="leader",
        extra={
            "team_id": "team",
            "team_message_bus": AsyncMock(),
            "event_emitter": SimpleNamespace(emit=emit),
        },
    )
    dispatched = asyncio.create_task(
        assign_team_task({"agent_id": "member", "task_description": "local"}, context)
    )
    try:
        task_id = await asyncio.wait_for(announced.get(), 2)
        async with sessions() as db:
            assert await SQLiteTaskRepository(db).get_by_id(task_id) is None
        async with subscription(app, task_id) as read:
            begin.set()
            event = frame(await read())
            assert event["event_type"] == "task:started"
            assert event["data"] == {"member": True, "taskId": task_id}
        assert (await asyncio.wait_for(dispatched, 2)).success
    finally:
        begin.set()
        await asyncio.gather(dispatched, return_exceptions=True)
    assert not storage.base_path.exists()


async def test_no_storage_stream_skips_live_events_at_or_before_cursor(disk):
    from src.application.agent_loop.stream_event import StreamEventService

    service = StreamEventService()
    app = app_with(service)
    async with subscription(app, "memory-only", 3) as read:
        for i in range(4):
            await service.emit("memory-only", "tool:result", {"n": i})
        assert frame(await read())["id"] == "4"
    assert await service.get_all_events("memory-only") == []


async def test_concurrent_cold_connections_acquire_one_execution_handle(disk, monkeypatch):
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.errors import GraphInterrupt

    from src.infrastructure.agent.file_backed_saver import write_snapshot
    from src.infrastructure.agent.workflow_builder import AgentWorkflowBuilder

    storage, sessions = disk
    item = await task(sessions, "thread", TaskStatus.RUNNING)
    folder = storage.create_task_dir(item.session_id, item.id)
    write_snapshot(MemorySaver(), folder / "checkpointer.json", item.id)
    started, finish = asyncio.Event(), asyncio.Event()
    invocations = []

    async def ainvoke(value, config, *, interrupt_after):
        assert interrupt_after == ["save_checkpoint"]
        invocations.append(config["configurable"]["thread_id"])
        started.set()
        await finish.wait()
        raise GraphInterrupt(())

    monkeypatch.setattr(
        AgentWorkflowBuilder,
        "build_with_checkpointer",
        lambda saver: SimpleNamespace(
            ainvoke=ainvoke,
            aget_state=AsyncMock(return_value=SimpleNamespace(
                values={"current_turn": 1}, next=("save_checkpoint",), tasks=(),
            )),
        ),
    )
    app = app_with(get_event_service())
    resume = sse_stream._try_resume_task
    both_entered = asyncio.Barrier(2)
    returned = asyncio.Queue()

    async def synchronized_resume(*args):
        # Both HTTP subscriptions reached cold recovery before either callback owns a handle.
        await asyncio.wait_for(both_entered.wait(), 2)
        await resume(*args)
        returned.put_nowait(None)

    monkeypatch.setattr(sse_stream, "_try_resume_task", synchronized_resume)
    try:
        async with subscription(app, item.id), subscription(app, item.id):
            await asyncio.wait_for(returned.get(), 2)
            await asyncio.wait_for(returned.get(), 2)
            await asyncio.wait_for(started.wait(), 2)
            assert invocations == [item.id]
            handle = app.state.running_tasks[item.id]
    finally:
        finish.set()
    await handle
    await asyncio.sleep(0)
    assert item.id not in app.state.running_tasks


@pytest.mark.parametrize(
    "suffix, expected_history, damaged_line",
    [
        (b'{"seq":900,"type":"llm:chunk","data":{"private_payload":', [], 2),
        (b'{"seq":900,"data":{"private_payload":"\xe4\xb8', [], 2),
        (b'{"seq":7,"type":"tool:result","data":{"v":"last"}}', [7], None),
        (b'not-json-private_payload\n{"seq":7,"type":"tool:result","data":{"v":"last"}}\n', [7], 2),
        (b'{"seq":900,"type":"llm:chunk","data":null}\n{"seq":"7","type":"tool:result"}', [7], 2),
    ],
    ids=[
        "torn-json",
        "torn-utf8",
        "complete-record-without-newline",
        "damaged-middle-line",
        "invalid-event-fields",
    ],
)
async def test_replay_and_append_preserve_interrupted_log_bytes(
    disk, suffix, expected_history, damaged_line, caplog
):
    storage, sessions = disk
    item = await task(sessions, "interrupted", TaskStatus.RUNNING)
    directory = storage.create_task_dir(item.session_id, item.id)
    path = directory / "events.jsonl"
    original = b'{"seq":4, "type":"task-started","data":{},"timestamp":"old"}\n' + suffix
    path.write_bytes(original)
    cold = get_event_service()
    old_events = [json.loads(raw) for raw in await cold.get_events_after(item.id, "4")]
    assert [int(event["id"]) for event in old_events] == expected_history
    assert path.read_bytes() == original
    if damaged_line is not None:
        assert str(path) in caplog.text
        assert f"line {damaged_line}" in caplog.text
        assert "private_payload" not in caplog.text

    last = max([4, *expected_history])
    writer = get_event_service()
    await writer.emit_llm_chunk(item.id, 1, "新")
    await writer.emit(item.id, "task:completed", {"result": "ok"})
    content = path.read_bytes()
    assert content.startswith(original)
    appended = content[len(original) :]
    if not original.endswith(b"\n"):
        assert appended.startswith(b"\n")
    new_rows = [json.loads(line) for line in appended.splitlines() if line]
    assert [(row["seq"], row["type"]) for row in new_rows] == [
        (last + 1, "llm:chunk"),
        (last + 2, "task:completed"),
    ]
    restarted = get_event_service()
    replayed = [json.loads(raw) for raw in await restarted.get_events_after(item.id, str(last))]
    assert [int(row["id"]) for row in replayed] == [last + 1, last + 2]
    assert replayed[0]["data"]["text"] == "新"
    assert path.read_bytes() == content


async def test_failed_chunk_flush_keeps_only_unwritten_chunks_for_retry(disk, monkeypatch):
    from src.application.agent_loop.stream_event import StreamEventService

    storage, sessions = disk
    item = await task(sessions, "write-error", TaskStatus.RUNNING)
    directory = storage.create_task_dir(item.session_id, item.id)
    path = directory / "events.jsonl"
    service = StreamEventService(storage, chunk_flush_size=2)
    service.set_task_dir(item.id, directory)
    original = storage.append_event
    partial = b'{"seq":2,"type":"llm:chunk","data":'
    interrupted = False

    def append(task_dir, event):
        nonlocal interrupted
        if event["seq"] == 2 and not interrupted:
            interrupted = True
            with path.open("ab") as stream:
                stream.write(partial)
            raise OSError("simulated interrupted write")
        original(task_dir, event)

    monkeypatch.setattr(storage, "append_event", append)
    await service.emit_llm_chunk(item.id, 1, "first")
    with pytest.raises(OSError, match="interrupted write"):
        await service.emit_llm_chunk(item.id, 1, "second")
    await service.emit(item.id, "task:completed", {})
    assert partial + b"\n" in path.read_bytes()
    events = storage.read_events(directory)
    assert [event["seq"] for event in events] == [1, 2, 3]
    assert events[1]["data"]["text"] == "second"


async def test_late_team_streams_replay_assignment_and_member_approval(disk, tmp_path, monkeypatch):
    from langchain_core.messages import AIMessageChunk, ToolMessage
    from src.domain.agent import Agent
    from src.domain.team.entity import Team
    from src.domain.team.member import TeamMember
    from src.domain.team.values import TeamRole
    from src.domain.tools import RegisteredTool, ToolPolicy
    from src.infrastructure.agent import SQLiteAgentRepository, graph_resume_manager as resumes
    from src.infrastructure.database import Base
    from src.infrastructure.llm import llm_provider_impl
    from src.infrastructure.repositories.sqlite_team_repo import SQLiteTeamRepository
    from src.infrastructure.tools.register import decorator
    from src.presentation.routes import tasks as task_routes

    _, sessions = disk
    engine = sessions.kw["bind"]
    async with engine.begin() as db:
        await db.exec_driver_sql("PRAGMA journal_mode=WAL")
        await db.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        agents, teams_repo = SQLiteAgentRepository(db), SQLiteTeamRepository(db)
        await agents.add(Agent(id="lead", name="Lead"))
        await agents.add(Agent(id="worker", name="Worker"))
        await teams_repo.add(Team(id="review", name="Review", leader_id="lead"))
        await teams_repo.add_member(
            TeamMember(team_id="review", agent_id="lead", role=TeamRole.LEADER)
        )
        await teams_repo.add_member(
            TeamMember(team_id="review", agent_id="worker", role=TeamRole.MEMBER)
        )

    manager = resumes.GraphResumeManager()
    monkeypatch.setattr(resumes, "_default_resume_manager", manager)
    dependencies.get_pending_approval_registry.cache_clear()
    monkeypatch.setattr(database, "async_engine", engine)
    note = AsyncMock()
    tools = dependencies.create_tool_registry().list_tools()
    inert = RegisteredTool(name="shell", description="Local review", func=note, policy=ToolPolicy())
    monkeypatch.setattr(
        decorator,
        "get_collected_tools",
        lambda: [inert if tool.name == "shell" else tool for tool in tools],
    )
    member_seen = asyncio.Future()

    class OfflineTeamModel:
        def create_chat_model(self, model):
            return self

        def bind_tools(self, tools):
            return self

        async def astream(self, messages, config):
            task_id = config["metadata"]["task_id"]
            if isinstance(messages[-1], ToolMessage):
                yield AIMessageChunk(content="Review complete")
            elif task_id.startswith("team-sub-"):
                member_seen.set_result(task_id)
                yield AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "shell",
                            "id": "note",
                            "args": {"command": "echo preview > note.txt"},
                        }
                    ],
                )
            else:
                yield AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "assign_team_task",
                            "id": "assignment",
                            "args": {"agent_id": "worker", "task_description": "Review note"},
                        }
                    ],
                )

    model = OfflineTeamModel()
    monkeypatch.setattr(dependencies, "get_llm_provider", lambda: model)
    monkeypatch.setattr(llm_provider_impl, "LLMProviderImpl", lambda: model)
    run_team = dependencies.run_team_execution
    worker_finished = asyncio.Event()

    async def observe_worker(*args, **kwargs):
        try:
            return await run_team(*args, **kwargs)
        finally:
            worker_finished.set()

    monkeypatch.setattr(dependencies, "run_team_execution", observe_worker)
    app = app_with(get_event_service())
    app.include_router(teams.router)
    app.include_router(task_routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        accepted = await client.post(
            "/api/teams/review/execute", json={"goal": "Review", "workspace": str(tmp_path)}
        )
        assert accepted.status_code == 202
        leader = accepted.json()["execution_id"]
        child = await asyncio.wait_for(member_seen, 5)
        async with asyncio.timeout(5):
            while not await manager.get(child):
                await asyncio.sleep(0.005)
        body = {"toolCallId": "note", "decision": "deny", "sub_task_id": child}
        try:
            assert engine.pool.checkedout() == 0
            # The browser opens after the card was offered. No subscriber was present before this point.
            archive = get_event_service()
            recorded = [
                [json.loads(row)["event_type"] for row in await archive.get_all_events(task_id)]
                for task_id in (leader, child)
            ]
            assert (
                "team:task:assigned" in recorded[0],
                "tool:confirmation_required" in recorded[1],
            ) == (True, True)
            cold = app_with(get_event_service())
            async with subscription(cold, leader) as read:
                while (entry := frame(await read()))["event_type"] != "team:task:assigned":
                    pass
            assert entry["data"]["task_id"] == child
            async with subscription(cold, child) as read:
                while (entry := frame(await read()))["event_type"] != "tool:confirmation_required":
                    pass
            assert (entry["data"]["taskId"], entry["data"]["toolCallId"]) == (child, "note")
        finally:
            decision = await client.post(f"/api/tasks/{child}/approvals", json=body)
            assert decision.status_code == 200, decision.text
            await asyncio.wait_for(worker_finished.wait(), 5)
            assert engine.pool.checkedout() == 0
            async with sessions() as db:
                team = await SQLiteTeamRepository(db).get_by_id("review")
        assert team.status.value == "completed"
        note.assert_not_awaited()


async def test_team_with_unavailable_event_directory_can_still_publish_live(disk):
    storage, _ = disk
    storage.base_path.parent.mkdir(parents=True)
    storage.base_path.write_text("blocked")
    service = get_event_service()
    queue = await service.subscribe("execution")
    service.start_task_stream("session", "execution")
    await service.emit("execution", "team:execution:started", {})
    assert json.loads(queue.get_nowait())["event_type"] == "team:execution:started"
    assert storage.base_path.read_text() == "blocked"
