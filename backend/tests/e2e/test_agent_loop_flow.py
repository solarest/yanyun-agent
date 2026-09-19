"""Critical path: send a message, run the agent loop, stream the events back."""

from httpx import AsyncClient

from tests.e2e.conftest import collect_sse_events, script_llm, wait_for_task_status
from tests.e2e.fake_llm import text_response


async def test_send_message_runs_the_loop_and_completes_the_task(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("All done.")])

    response = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "please finish the job"},
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["user_message"]["role"] == "user"
    assert body["user_message"]["content"] == "please finish the job"

    task = await wait_for_task_status(client, body["task_id"], {"completed", "failed"})
    assert task["status"] == "completed", task


async def test_agent_loop_persists_the_assistant_reply(
    client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("Here is your answer.")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "ask a question"},
    )
    await wait_for_task_status(client, send.json()["task_id"], {"completed", "failed"})

    detail = await client.get(f"/api/agents/{agent['id']}/sessions/{session['id']}")
    assert detail.status_code == 200
    messages = detail.json()["messages"]

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "Here is your answer."
    assert messages[1]["task_id"] == send.json()["task_id"]


async def test_sse_stream_replays_the_full_event_sequence(
    app: object, client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("Streamed reply.")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "stream this"},
    )
    task_id = send.json()["task_id"]
    await wait_for_task_status(client, task_id, {"completed", "failed"})

    events, status, headers = await collect_sse_events(app, task_id)
    types = [e["event_type"] for e in events]

    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert "task:started" in types
    assert "llm:chunk" in types
    assert "llm:complete" in types
    assert types[-1] == "task:completed"

    # The protocol event line is what the frontend's EventSource subscribes to.
    assert next(e["sse_event_name"] for e in events if e["event_type"] == "task:completed") == (
        "task-completed"
    )

    complete = next(e for e in events if e["event_type"] == "llm:complete")
    assert complete["data"]["fullText"] == "Streamed reply."
    assert all(e["data"]["taskId"] == task_id for e in events)


async def test_sse_stream_ids_are_monotonic_and_unique(
    app: object, client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("ordered events")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "check ordering"},
    )
    task_id = send.json()["task_id"]
    await wait_for_task_status(client, task_id, {"completed", "failed"})

    events, _, _ = await collect_sse_events(app, task_id)
    ids = [int(e["id"]) for e in events]

    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


async def test_sse_resume_from_last_event_id_skips_already_seen_events(
    app: object, client: AsyncClient, agent: dict, session: dict
) -> None:
    script_llm([text_response("resumable")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "resume me"},
    )
    task_id = send.json()["task_id"]
    await wait_for_task_status(client, task_id, {"completed", "failed"})

    full, _, _ = await collect_sse_events(app, task_id)
    cutoff = full[len(full) // 2]["id"]

    resumed, _, _ = await collect_sse_events(
        app, task_id, headers={"Last-Event-ID": cutoff}
    )

    assert all(int(e["id"]) > int(cutoff) for e in resumed)
    assert len(resumed) < len(full)


async def test_sse_stream_attached_during_run_receives_live_events(
    app: object, client: AsyncClient, agent: dict, session: dict
) -> None:
    """Attach before the loop finishes; events must arrive over the live queue."""
    script_llm([text_response("Live reply.")])

    send = await client.post(
        f"/api/agents/{agent['id']}/sessions/{session['id']}/messages",
        json={"content": "watch me run"},
    )
    task_id = send.json()["task_id"]

    events, status, _ = await collect_sse_events(app, task_id)

    assert status == 200
    assert [e["event_type"] for e in events][-1] == "task:completed"

    task = await wait_for_task_status(client, task_id, {"completed", "failed"})
    assert task["status"] == "completed"
