"""E2E coverage for /api/agents/{agent_id}/sessions."""

from httpx import AsyncClient

from tests.e2e.conftest import script_llm, wait_for_task_status
from tests.e2e.fake_llm import text_response


# ── POST sessions ─────────────────────────────────────────


async def test_create_session_returns_the_session(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"title": "My Session"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "My Session"
    assert body["agent_id"] == agent["id"]
    assert body["message_count"] == 0


async def test_create_session_without_a_title_still_succeeds(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(f"/api/agents/{agent['id']}/sessions", json={})

    assert response.status_code == 201
    assert response.json()["agent_id"] == agent["id"]


async def test_create_session_for_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.post("/api/agents/does-not-exist/sessions", json={})

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "AGENT_NOT_FOUND"


async def test_create_session_with_oversized_title_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"title": "t" * 201}
    )

    assert response.status_code == 422


# ── GET sessions ──────────────────────────────────────────


async def test_list_sessions_returns_sessions_for_the_agent(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/sessions")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["data"][0]["id"] == session["id"]


async def test_list_sessions_is_scoped_to_the_agent(client: AsyncClient) -> None:
    first = await client.post("/api/agents", json={"name": "A"})
    second = await client.post("/api/agents", json={"name": "B"})
    await client.post(f"/api/agents/{first.json()['id']}/sessions", json={})

    response = await client.get(f"/api/agents/{second.json()['id']}/sessions")

    assert response.json()["total"] == 0


async def test_list_sessions_respects_pagination(client: AsyncClient, agent: dict) -> None:
    for index in range(3):
        await client.post(
            f"/api/agents/{agent['id']}/sessions", json={"title": f"S{index}"}
        )

    response = await client.get(
        f"/api/agents/{agent['id']}/sessions", params={"page_size": 2}
    )

    assert len(response.json()["data"]) == 2


# ── GET session detail ────────────────────────────────────


async def test_get_session_detail_includes_messages(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("reply")])
    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "hello"},
    )
    await wait_for_task_status(client, send.json()["task_id"], {"completed", "failed"})

    detail = await client.get(f"/api/agents/{agent['id']}/sessions/{session['id']}")

    assert detail.status_code == 200
    body = detail.json()
    assert body["session"]["id"] == session["id"]
    assert len(body["messages"]) == 2


async def test_get_session_detail_with_no_messages_returns_empty_list(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/sessions/{session['id']}")

    assert response.json()["messages"] == []


async def test_get_unknown_session_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/sessions/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "SESSION_NOT_FOUND"


async def test_get_session_under_a_different_agent_returns_404(client: AsyncClient) -> None:
    owner = await client.post("/api/agents", json={"name": "Owner"})
    intruder = await client.post("/api/agents", json={"name": "Intruder"})
    created = await client.post(
        f"/api/agents/{owner.json()['id']}/sessions", json={"title": "Private"}
    )

    response = await client.get(
        f"/api/agents/{intruder.json()['id']}/sessions/{created.json()['id']}"
    )

    assert response.status_code == 404


# ── GET active-tasks ──────────────────────────────────────


async def test_active_tasks_is_empty_for_a_new_session(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    response = await client.get(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/active-tasks"
    )

    assert response.status_code == 200
    assert response.json()["tasks"] == []


async def test_active_tasks_lists_a_running_task(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    from tests.e2e.conftest import slow_llm

    slow_llm(1.0)
    script_llm([text_response("slow reply")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "take your time"},
    )

    response = await client.get(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/active-tasks"
    )

    task_ids = [t["task_id"] for t in response.json()["tasks"]]
    assert send.json()["task_id"] in task_ids


async def test_active_tasks_for_unknown_session_returns_404(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.get(
        f"/api/agents/{agent['id']}/sessions/does-not-exist/active-tasks"
    )

    assert response.status_code == 404


# ── PATCH session ─────────────────────────────────────────


async def test_update_session_title(client: AsyncClient, agent: dict, session: dict) -> None:
    response = await client.patch(
        f"/api/agents/{agent['id']}/sessions/{session['id']}", json={"title": "Renamed"}
    )

    assert response.status_code == 200
    assert response.json()["title"] == "Renamed"


async def test_update_session_status(client: AsyncClient, agent: dict, session: dict) -> None:
    response = await client.patch(
        f"/api/agents/{agent['id']}/sessions/{session['id']}", json={"status": "archived"}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "archived"


async def test_update_unknown_session_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.patch(
        f"/api/agents/{agent['id']}/sessions/does-not-exist", json={"title": "x"}
    )

    assert response.status_code == 404


# ── DELETE session ────────────────────────────────────────


async def test_delete_session_removes_it(client: AsyncClient, agent: dict, session: dict) -> None:
    response = await client.delete(
        f"/api/agents/{agent['id']}/sessions/{session['id']}"
    )

    assert response.status_code == 204

    follow_up = await client.get(f"/api/agents/{agent['id']}/sessions/{session['id']}")
    assert follow_up.status_code == 404


async def test_delete_unknown_session_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.delete(
        f"/api/agents/{agent['id']}/sessions/does-not-exist"
    )

    assert response.status_code == 404


# ── POST messages ─────────────────────────────────────────


async def test_send_message_returns_accepted_with_a_task_id(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("ok")])

    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "do something"},
    )

    assert response.status_code == 202
    assert response.json()["task_id"]


async def test_send_message_applies_model_and_max_turns(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("ok")])

    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "hi", "model": "gpt-4o", "max_turns": 5},
    )

    task = await client.get(f"/api/tasks/{response.json()['task_id']}")
    assert task.json()["model"] == "gpt-4o"
    assert task.json()["max_turns"] == 5


async def test_send_message_with_empty_content_returns_422(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages", json={"content": ""}
    )

    assert response.status_code == 422


async def test_send_message_with_max_turns_above_limit_returns_422(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "hi", "max_turns": 501},
    )

    assert response.status_code == 422


async def test_send_message_to_unknown_session_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/does-not-exist/messages",
        json={"content": "hi"},
    )

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "SESSION_NOT_FOUND"


async def test_send_message_to_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.post(
        "/api/agents/does-not-exist/sessions/any/messages", json={"content": "hi"}
    )

    assert response.status_code == 404


async def test_message_count_increases_after_a_run(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("done")])
    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "count me"},
    )
    await wait_for_task_status(client, send.json()["task_id"], {"completed", "failed"})

    listing = await client.get(f"/api/agents/{agent['id']}/sessions")

    assert listing.json()["data"][0]["message_count"] == 2
