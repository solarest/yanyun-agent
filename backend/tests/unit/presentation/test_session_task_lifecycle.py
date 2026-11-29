"""HTTP message submission shares the use case's cancellable background task."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.application.agent_loop.send_message import SendMessageUseCase
from src.application.tasks.management import TaskManagementUseCase
from src.domain.agent import Agent
from src.domain.session import Session
from src.domain.task.entity import Task, TaskStatus
from src.presentation import dependencies
from src.presentation.routes import sessions


@pytest.mark.parametrize("replace", [False, True])
async def test_completed_send_releases_only_its_own_running_handle(replace):
    agent = Agent(name="test")
    session = Session(agent_id=agent.id)
    agents, session_repo, messages = AsyncMock(), AsyncMock(), AsyncMock()
    agents.get_by_id.return_value = agent
    session_repo.get_by_id.return_value = session
    messages.add.side_effect = lambda message: message

    finish = asyncio.Event()

    async def run(**kwargs):
        await finish.wait()

    runner = AsyncMock()
    runner.run.side_effect = run
    app = FastAPI()
    app.include_router(sessions.router)
    registry = app.state.running_tasks = {}
    use_case = SendMessageUseCase(
        session_repo, messages, event_emitter=object(), tool_registry=object(),
        running_tasks=registry, loop_runner=runner,
    )
    app.dependency_overrides[dependencies.get_agent_repository] = lambda: agents
    app.dependency_overrides[dependencies.get_session_repository] = lambda: session_repo
    app.dependency_overrides[dependencies.get_send_message_use_case] = lambda: use_case
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/agents/{agent.id}/sessions/{session.id}/messages", json={"content": "hello"},
        )
    assert response.status_code == 202
    assert response.json()["user_message"]["content"] == "hello"
    task_id = response.json()["task_id"]
    submitted = registry[task_id]
    replacement = None
    if replace:
        replacement = registry[task_id] = asyncio.create_task(asyncio.Event().wait())
    finish.set()
    await submitted
    await asyncio.sleep(0)
    if replace:
        try:
            assert registry.get(task_id) is replacement
            tasks = AsyncMock()
            tasks.get_by_id.return_value = Task(id=task_id, status=TaskStatus.RUNNING)
            management = TaskManagementUseCase(tasks, agents, running_tasks=registry)
            assert (await management.cancel(task_id))["cancelled"]
            with pytest.raises(asyncio.CancelledError):
                await replacement
        finally:
            replacement.cancel()
            await asyncio.gather(replacement, return_exceptions=True)
    else:
        assert task_id not in registry
