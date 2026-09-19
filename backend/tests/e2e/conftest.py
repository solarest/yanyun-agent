"""E2E fixtures: in-process ASGI app on an isolated SQLite DB with a scripted LLM.

The production DB path is hardcoded at module import in `database/session.py`, and five
call sites reach `async_engine` / `AsyncSessionLocal` directly instead of going through
FastAPI DI. So isolation works by rebinding those module attributes before the app is
built — `app.dependency_overrides` alone would leave the background-task paths writing
to the real `backend/app.db`.

Every fixture is function-scoped so each test gets its own database and event store.
"""

import asyncio
import json
from pathlib import Path
from typing import AsyncIterator, Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from tests.e2e.fake_llm import (
    ScriptedChatModel,
    clear_llm_delay,
    clear_script,
    script_responses,
    set_llm_delay,
)

_SQLITE_CONNECT_ARGS = {"check_same_thread": False, "timeout": 30}


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "e2e.db")


@pytest.fixture(autouse=True)
def isolated_db(
    db_path: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Rebind every engine/session factory to a throwaway SQLite file."""
    from src.application.tools import sub_agent_runtime
    from src.infrastructure.database import session as db_session

    sync_engine = create_engine(f"sqlite:///{db_path}", connect_args=_SQLITE_CONNECT_ARGS)
    async_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args=_SQLITE_CONNECT_ARGS,
        pool_size=10,
        max_overflow=20,
        pool_timeout=30,
    )

    monkeypatch.setattr(db_session, "sync_engine", sync_engine)
    monkeypatch.setattr(db_session, "async_engine", async_engine)
    monkeypatch.setattr(
        db_session,
        "SessionLocal",
        sessionmaker(autocommit=False, autoflush=False, bind=sync_engine),
    )
    monkeypatch.setattr(
        db_session,
        "AsyncSessionLocal",
        sessionmaker(
            bind=async_engine, class_=AsyncSession, autocommit=False,
            autoflush=False, expire_on_commit=False,
        ),
    )
    # Imported at module scope, so it keeps the original binding unless rebound here.
    monkeypatch.setattr(sub_agent_runtime, "AsyncSessionLocal", db_session.AsyncSessionLocal)

    yield

    sync_engine.dispose()


@pytest.fixture(autouse=True)
def isolated_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Path]]:
    """Keep skill uploads, stream events, and logs out of the working tree."""
    from src.application.services import session_file_storage as sfs

    session_root = tmp_path / "sessions"
    skill_root = tmp_path / "skills"
    log_root = tmp_path / "logs"

    class TempSessionFileStorage(sfs.SessionFileStorage):
        def __init__(self, base_path: str = "") -> None:
            super().__init__(str(session_root))

    monkeypatch.setattr(sfs, "SessionFileStorage", TempSessionFileStorage)
    monkeypatch.setenv("LLM_LOG_DIR", str(log_root))

    yield {"sessions": session_root, "skills": skill_root, "logs": log_root}


@pytest.fixture(autouse=True)
def scripted_llm(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Route every chat-model creation through the deterministic fake."""
    from src.infrastructure.llm import llm_provider_impl

    def fake_create_chat_model(
        model: str | None = None,
        temperature: float = 0.7,
        provider: str | None = None,
    ) -> ScriptedChatModel:
        return ScriptedChatModel()

    monkeypatch.setattr(llm_provider_impl, "_create_chat_model", fake_create_chat_model)

    clear_script()
    clear_llm_delay()
    yield
    clear_script()
    clear_llm_delay()


@pytest.fixture
def app(
    isolated_db: None, isolated_disk: dict[str, Path]
) -> Iterator[object]:
    """The real FastAPI app, wired to the isolated backends."""
    from src.application.skills.storage import SkillStorageService
    from src.presentation.app import create_app
    from src.presentation.dependencies import get_skill_storage_service

    application = create_app()
    application.dependency_overrides[get_skill_storage_service] = (
        lambda: SkillStorageService(storage_root=isolated_disk["skills"])
    )

    yield application

    application.dependency_overrides.clear()


@pytest.fixture
async def client(app: object) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://e2e") as http:
        yield http


@pytest.fixture
async def agent(client: AsyncClient) -> dict[str, object]:
    """A freshly created agent, used as the anchor for most nested resources."""
    response = await client.post(
        "/api/agents",
        json={"name": "E2E Agent", "description": "fixture agent", "vibes": ["calm"]},
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
async def session(client: AsyncClient, agent: dict[str, object]) -> dict[str, object]:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"title": "E2E Session"}
    )
    assert response.status_code == 201, response.text
    return response.json()


def script_llm(messages: list[AIMessage]) -> None:
    """Queue canned LLM responses for the next agent-loop run."""
    script_responses(messages)


def slow_llm(seconds: float) -> None:
    """Delay each LLM response so a task stays running long enough to be cancelled."""
    set_llm_delay(seconds)


async def wait_for_task_status(
    client: AsyncClient,
    task_id: str,
    expected: set[str],
    attempts: int = 60,
) -> dict[str, object]:
    """Poll the task endpoint until it reaches one of `expected` statuses."""
    task: dict[str, object] = {}
    for _ in range(attempts):
        response = await client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200, response.text
        task = response.json()
        if task["status"] in expected:
            return task
        await asyncio.sleep(0.1)

    raise AssertionError(f"task {task_id} never reached {expected}; last status: {task['status']}")


def _parse_sse_frame(frame: str) -> dict | None:
    """Decode one SSE frame, ignoring heartbeat comments.

    The JSON payload carries `event_type` in colon form ("task:completed") while the
    protocol `event:` line uses hyphens ("task-completed"); both are captured.
    """
    data_lines: list[str] = []
    protocol_name: str | None = None
    for line in frame.split("\n"):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif line.startswith("event:"):
            protocol_name = line[6:].strip()
    if not data_lines:
        return None
    event = json.loads("\n".join(data_lines))
    event["sse_event_name"] = protocol_name
    return event


async def collect_sse_events(
    app: object,
    task_id: str,
    headers: dict[str, str] | None = None,
    until: object = None,
    limit: int = 200,
    disconnect_after: float = 20.0,
) -> tuple[list[dict], int, dict[str, str]]:
    """Read the SSE endpoint by driving the ASGI app directly.

    `httpx.ASGITransport` buffers the whole body before returning a response, so an
    indefinitely-running StreamingResponse can never be read through `AsyncClient`.
    Driving the app lets the test emit `http.disconnect` once it has enough events,
    which is the same signal a real browser closing the stream would send.

    A watchdog forces the disconnect after `disconnect_after` seconds so a stream that
    never reaches the stop condition fails the test instead of hanging the suite.
    """
    stop = until or (lambda event: event["event_type"] == "task:completed")
    collected: list[dict] = []
    pending = ""
    disconnect = asyncio.Event()
    request_sent = False
    status_holder: dict[str, int] = {}
    header_holder: dict[str, str] = {}

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        nonlocal pending
        if message["type"] == "http.response.start":
            status_holder["status"] = message["status"]
            header_holder.update(
                {k.decode().lower(): v.decode() for k, v in message["headers"]}
            )
        elif message["type"] == "http.response.body":
            pending += message.get("body", b"").decode("utf-8")
            while "\n\n" in pending:
                frame, pending = pending.split("\n\n", 1)
                event = _parse_sse_frame(frame)
                if event is None:
                    continue
                collected.append(event)
                if stop(event) or len(collected) >= limit:
                    disconnect.set()

    raw_headers = [(b"host", b"e2e")] + [
        (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/tasks/{task_id}/stream",
        "raw_path": f"/api/tasks/{task_id}/stream".encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("e2e", 80),
    }

    async def watchdog() -> None:
        try:
            await asyncio.wait_for(disconnect.wait(), timeout=disconnect_after)
        except asyncio.TimeoutError:
            disconnect.set()

    watchdog_task = asyncio.create_task(watchdog())
    try:
        await app(scope, receive, send)
    finally:
        watchdog_task.cancel()

    return collected, status_holder.get("status", 0), header_holder
