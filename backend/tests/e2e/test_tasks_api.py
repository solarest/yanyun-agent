"""E2E coverage for /api/tasks, including cancellation and command approvals."""

import pytest
from httpx import AsyncClient

from tests.e2e.conftest import script_llm, slow_llm, wait_for_task_status
from tests.e2e.fake_llm import text_response


# ── POST /api/tasks ───────────────────────────────────────


async def test_create_task_returns_idle_task(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tasks", json={"message": "build it", "workspace": "/tmp/e2e"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["message"] == "build it"
    assert body["workspace"] == "/tmp/e2e"
    assert body["status"] == "idle"
    assert body["max_turns"] == 100
    assert body["model"] == "gpt-4"


async def test_create_task_with_an_agent(client: AsyncClient, agent: dict) -> None:
    response = await client.post(
        "/api/tasks",
        json={"message": "m", "workspace": "/tmp/e2e", "agent_id": agent["id"]},
    )

    assert response.status_code == 201
    assert response.json()["agent_id"] == agent["id"]


async def test_create_task_with_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tasks",
        json={"message": "m", "workspace": "/tmp/e2e", "agent_id": "does-not-exist"},
    )

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "AGENT_NOT_FOUND"


async def test_create_task_without_message_returns_422(client: AsyncClient) -> None:
    response = await client.post("/api/tasks", json={"workspace": "/tmp/e2e"})

    assert response.status_code == 422


async def test_create_task_without_workspace_returns_422(client: AsyncClient) -> None:
    response = await client.post("/api/tasks", json={"message": "m"})

    assert response.status_code == 422


async def test_create_task_with_max_turns_above_limit_returns_422(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e", "max_turns": 501}
    )

    assert response.status_code == 422


async def test_create_task_with_oversized_message_returns_422(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tasks", json={"message": "m" * 10001, "workspace": "/tmp/e2e"}
    )

    assert response.status_code == 422


# ── GET /api/tasks ────────────────────────────────────────


async def test_list_tasks_returns_created_tasks(client: AsyncClient) -> None:
    await client.post("/api/tasks", json={"message": "one", "workspace": "/tmp/e2e"})
    await client.post("/api/tasks", json={"message": "two", "workspace": "/tmp/e2e"})

    response = await client.get("/api/tasks")

    assert response.status_code == 200
    assert response.json()["total"] == 2


async def test_list_tasks_includes_cost_breakdown(client: AsyncClient) -> None:
    await client.post("/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"})

    response = await client.get("/api/tasks")

    cost = response.json()["data"][0]["cost"]
    assert {"prompt_tokens", "completion_tokens", "total_tokens", "total_cost"} <= set(cost)


# ── GET /api/tasks/{id} ───────────────────────────────────


async def test_get_task_returns_details(client: AsyncClient) -> None:
    created = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"}
    )

    response = await client.get(f"/api/tasks/{created.json()['id']}")

    assert response.status_code == 200
    assert response.json()["id"] == created.json()["id"]


async def test_get_unknown_task_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/tasks/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "TASK_NOT_FOUND"


# ── POST /api/tasks/{id}/cancel ───────────────────────────


async def test_cancel_running_task_succeeds(client: AsyncClient, agent: dict, session: dict) -> None:
    slow_llm(1.5)
    script_llm([text_response("never reaches the user")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "long running"},
    )
    task_id = send.json()["task_id"]

    # Cancel only once the loop is genuinely in flight; cancelling earlier races the
    # graph startup and leaves the task stuck in running.
    await wait_for_task_status(client, task_id, {"running"})

    response = await client.post(f"/api/tasks/{task_id}/cancel")

    assert response.status_code == 200
    assert response.json()["task_id"] == task_id

    task = await wait_for_task_status(client, task_id, {"cancelled"})
    assert task["status"] == "cancelled"


async def test_cancel_idle_task_returns_409(client: AsyncClient) -> None:
    created = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"}
    )

    response = await client.post(f"/api/tasks/{created.json()['id']}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "TASK_NOT_RUNNING"


async def test_cancel_unknown_task_returns_404(client: AsyncClient) -> None:
    response = await client.post("/api/tasks/does-not-exist/cancel")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "TASK_NOT_FOUND"


# ── POST /api/tasks/{id}/approvals ────────────────────────


async def test_approval_for_unknown_task_returns_404(client: AsyncClient) -> None:
    response = await client.post(
        "/api/tasks/does-not-exist/approvals",
        json={"toolCallId": "call_1", "decision": "allow_once"},
    )

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "NO_PENDING_APPROVAL"


@pytest.mark.xfail(
    strict=True,
    reason="tasks.py:231 builds task_dir from task.session_id, which is None for tasks "
    "created via POST /api/tasks — the route raises TypeError and returns 500 "
    "instead of the documented 404.",
)
async def test_approval_without_a_pending_call_returns_404(client: AsyncClient) -> None:
    created = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"}
    )

    response = await client.post(
        f"/api/tasks/{created.json()['id']}/approvals",
        json={"toolCallId": "call_1", "decision": "allow_once"},
    )

    assert response.status_code == 404


async def test_approval_with_invalid_decision_returns_422(client: AsyncClient) -> None:
    created = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"}
    )

    response = await client.post(
        f"/api/tasks/{created.json()['id']}/approvals",
        json={"toolCallId": "call_1", "decision": "maybe"},
    )

    assert response.status_code == 422


async def test_approval_without_tool_call_id_returns_422(client: AsyncClient) -> None:
    created = await client.post(
        "/api/tasks", json={"message": "m", "workspace": "/tmp/e2e"}
    )

    response = await client.post(
        f"/api/tasks/{created.json()['id']}/approvals", json={"decision": "allow_once"}
    )

    assert response.status_code == 422
