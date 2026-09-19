"""E2E coverage for /api/teams."""

from pathlib import Path

from httpx import AsyncClient

from tests.e2e.conftest import script_llm
from tests.e2e.fake_llm import text_response


async def make_agent(client: AsyncClient, name: str) -> str:
    response = await client.post("/api/agents", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


# ── POST /api/teams ───────────────────────────────────────


async def test_create_team_returns_team_with_members(client: AsyncClient) -> None:
    leader = await make_agent(client, "Leader")
    member = await make_agent(client, "Member")

    response = await client.post(
        "/api/teams",
        json={
            "name": "Delivery Crew",
            "description": "Ships features",
            "leader_id": leader,
            "member_ids": [member],
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Delivery Crew"
    assert body["leader_id"] == leader
    assert body["member_count"] == 2


async def test_create_team_with_duplicate_name_returns_409(client: AsyncClient) -> None:
    leader = await make_agent(client, "Solo")
    payload = {"name": "Same Name", "leader_id": leader}
    await client.post("/api/teams", json=payload)

    response = await client.post("/api/teams", json=payload)

    assert response.status_code == 409


async def test_create_team_with_unknown_leader_returns_400(client: AsyncClient) -> None:
    response = await client.post(
        "/api/teams", json={"name": "Orphan", "leader_id": "does-not-exist"}
    )

    assert response.status_code == 400


async def test_create_team_with_unknown_member_returns_400(client: AsyncClient) -> None:
    leader = await make_agent(client, "Real Leader")

    response = await client.post(
        "/api/teams",
        json={"name": "Partial", "leader_id": leader, "member_ids": ["does-not-exist"]},
    )

    assert response.status_code == 400


async def test_create_team_with_empty_name_returns_422(client: AsyncClient) -> None:
    leader = await make_agent(client, "Named")

    response = await client.post("/api/teams", json={"name": "", "leader_id": leader})

    assert response.status_code == 422


async def test_create_team_without_leader_returns_422(client: AsyncClient) -> None:
    response = await client.post("/api/teams", json={"name": "No Leader"})

    assert response.status_code == 422


# ── GET /api/teams ────────────────────────────────────────


async def test_list_teams_returns_created_teams(client: AsyncClient) -> None:
    leader = await make_agent(client, "Lister")
    await client.post("/api/teams", json={"name": "Team A", "leader_id": leader})
    await client.post("/api/teams", json={"name": "Team B", "leader_id": leader})

    response = await client.get("/api/teams")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["page"] == 1
    assert body["page_size"] == 20
    assert {t["name"] for t in body["teams"]} == {"Team A", "Team B"}


async def test_list_teams_respects_page_size(client: AsyncClient) -> None:
    leader = await make_agent(client, "Pager")
    for index in range(3):
        await client.post(
            "/api/teams", json={"name": f"Paged {index}", "leader_id": leader}
        )

    response = await client.get("/api/teams", params={"page_size": 2})

    assert len(response.json()["teams"]) == 2


async def test_list_teams_rejects_page_size_above_maximum(client: AsyncClient) -> None:
    response = await client.get("/api/teams", params={"page_size": 101})

    assert response.status_code == 422


# ── GET /api/teams/{id} ───────────────────────────────────


async def test_get_team_detail_includes_members(client: AsyncClient) -> None:
    leader = await make_agent(client, "Detail Leader")
    member = await make_agent(client, "Detail Member")
    created = await client.post(
        "/api/teams",
        json={"name": "Detailed", "leader_id": leader, "member_ids": [member]},
    )

    response = await client.get(f"/api/teams/{created.json()['id']}")

    assert response.status_code == 200
    body = response.json()
    assert body["member_count"] == 2
    assert {m["agent_name"] for m in body["members"]} == {
        "Detail Leader", "Detail Member",
    }


async def test_get_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/teams/does-not-exist")

    assert response.status_code == 404


# ── PUT /api/teams/{id} ───────────────────────────────────


async def test_update_team_applies_partial_fields(client: AsyncClient) -> None:
    leader = await make_agent(client, "Update Leader")
    created = await client.post(
        "/api/teams", json={"name": "Before", "leader_id": leader}
    )

    response = await client.put(
        f"/api/teams/{created.json()['id']}", json={"description": "After"}
    )

    assert response.status_code == 200
    assert response.json()["description"] == "After"
    assert response.json()["name"] == "Before"


async def test_update_team_can_change_members(client: AsyncClient) -> None:
    leader = await make_agent(client, "Swap Leader")
    extra = await make_agent(client, "Swap Member")
    created = await client.post(
        "/api/teams", json={"name": "Swappable", "leader_id": leader}
    )

    response = await client.put(
        f"/api/teams/{created.json()['id']}", json={"member_ids": [extra]}
    )

    assert response.json()["member_count"] == 2


async def test_update_team_with_duplicate_name_returns_409(client: AsyncClient) -> None:
    leader = await make_agent(client, "Dup Leader")
    await client.post("/api/teams", json={"name": "Taken", "leader_id": leader})
    other = await client.post(
        "/api/teams", json={"name": "Free", "leader_id": leader}
    )

    response = await client.put(
        f"/api/teams/{other.json()['id']}", json={"name": "Taken"}
    )

    assert response.status_code == 409


async def test_update_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.put("/api/teams/does-not-exist", json={"name": "Ghost"})

    assert response.status_code == 404


# ── DELETE /api/teams/{id} ────────────────────────────────


async def test_delete_team_removes_it(client: AsyncClient) -> None:
    leader = await make_agent(client, "Delete Leader")
    created = await client.post(
        "/api/teams", json={"name": "Doomed", "leader_id": leader}
    )

    response = await client.delete(f"/api/teams/{created.json()['id']}")

    assert response.status_code == 204
    assert (await client.get(f"/api/teams/{created.json()['id']}")).status_code == 404


async def test_delete_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.delete("/api/teams/does-not-exist")

    assert response.status_code == 404


# ── GET /api/teams/{id}/members ───────────────────────────


async def test_list_members_returns_roles_and_names(client: AsyncClient) -> None:
    leader = await make_agent(client, "Members Leader")
    member = await make_agent(client, "Members Worker")
    created = await client.post(
        "/api/teams",
        json={"name": "Crew", "leader_id": leader, "member_ids": [member]},
    )

    response = await client.get(f"/api/teams/{created.json()['id']}/members")

    assert response.status_code == 200
    members = response.json()
    assert len(members) == 2
    assert all({"id", "agent_id", "agent_name", "role", "status"} <= set(m) for m in members)


async def test_list_members_of_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/teams/does-not-exist/members")

    assert response.status_code == 404


# ── POST /api/teams/{id}/execute ──────────────────────────


async def test_execute_team_returns_an_execution_id(client: AsyncClient) -> None:
    leader = await make_agent(client, "Execute Leader")
    created = await client.post(
        "/api/teams", json={"name": "Runnable", "leader_id": leader}
    )
    script_llm([text_response("goal achieved")])

    response = await client.post(
        f"/api/teams/{created.json()['id']}/execute", json={"goal": "ship it"}
    )

    assert response.status_code == 202
    body = response.json()
    assert body["team_id"] == created.json()["id"]
    assert body["execution_id"].startswith("team-")
    assert body["status"] == "started"
    assert body["execution_id"] in body["message"]


async def test_execute_team_reuses_a_supplied_session_id(client: AsyncClient) -> None:
    leader = await make_agent(client, "Session Leader")
    created = await client.post(
        "/api/teams", json={"name": "Clarify", "leader_id": leader}
    )
    script_llm([text_response("clarified")])

    response = await client.post(
        f"/api/teams/{created.json()['id']}/execute",
        json={"goal": "continue", "session_id": "fixed-session"},
    )

    assert response.json()["session_id"] == "fixed-session"


async def test_execute_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.post(
        "/api/teams/does-not-exist/execute", json={"goal": "nothing"}
    )

    assert response.status_code == 404


async def test_execute_team_without_goal_returns_422(client: AsyncClient) -> None:
    leader = await make_agent(client, "Goalless")
    created = await client.post(
        "/api/teams", json={"name": "No Goal", "leader_id": leader}
    )

    response = await client.post(f"/api/teams/{created.json()['id']}/execute", json={})

    assert response.status_code == 422


async def test_execute_team_with_max_turns_above_limit_returns_422(
    client: AsyncClient,
) -> None:
    leader = await make_agent(client, "Over Limit")
    created = await client.post(
        "/api/teams", json={"name": "Over", "leader_id": leader}
    )

    response = await client.post(
        f"/api/teams/{created.json()['id']}/execute", json={"goal": "x", "max_turns": 501}
    )

    assert response.status_code == 422


# ── GET /api/teams/{id}/workspace-files ───────────────────


async def test_workspace_files_lists_a_real_directory(
    client: AsyncClient, tmp_path: Path
) -> None:
    leader = await make_agent(client, "Files Leader")
    created = await client.post(
        "/api/teams", json={"name": "Filey", "leader_id": leader}
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("hello")
    (workspace / "nested").mkdir()

    response = await client.get(
        f"/api/teams/{created.json()['id']}/workspace-files",
        params={"path": str(workspace)},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workspace"] == str(workspace)
    by_name = {f["name"]: f for f in body["files"]}
    assert by_name["notes.txt"]["is_dir"] is False
    assert by_name["notes.txt"]["size"] == 5
    assert by_name["nested"]["is_dir"] is True


async def test_workspace_files_hides_dotfiles(client: AsyncClient, tmp_path: Path) -> None:
    leader = await make_agent(client, "Dot Leader")
    created = await client.post(
        "/api/teams", json={"name": "Dots", "leader_id": leader}
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".secret").write_text("hidden")
    (workspace / "visible.txt").write_text("shown")

    response = await client.get(
        f"/api/teams/{created.json()['id']}/workspace-files",
        params={"path": str(workspace)},
    )

    assert [f["name"] for f in response.json()["files"]] == ["visible.txt"]


async def test_workspace_files_for_missing_directory_returns_empty(
    client: AsyncClient,
) -> None:
    leader = await make_agent(client, "Missing Leader")
    created = await client.post(
        "/api/teams", json={"name": "Missing", "leader_id": leader}
    )

    response = await client.get(
        f"/api/teams/{created.json()['id']}/workspace-files",
        params={"path": "/tmp/definitely-not-here-e2e"},
    )

    assert response.json() == {"files": [], "workspace": "/tmp/definitely-not-here-e2e"}


async def test_workspace_files_of_unknown_team_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/teams/does-not-exist/workspace-files")

    assert response.status_code == 404
