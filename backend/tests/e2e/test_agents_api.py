"""E2E coverage for /api/agents and /api/llm."""

from httpx import AsyncClient


# ── POST /api/agents ──────────────────────────────────────


async def test_create_agent_returns_the_full_entity(client: AsyncClient) -> None:
    response = await client.post(
        "/api/agents",
        json={
            "name": "Code Reviewer",
            "description": "Reviews pull requests",
            "vibes": ["precise", "calm"],
            "identity_md": "# Identity",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Code Reviewer"
    assert body["description"] == "Reviews pull requests"
    assert body["vibes"] == ["precise", "calm"]
    assert body["identity_md"] == "# Identity"
    assert body["config_version"] == 1
    assert body["created_at"]
    assert body["updated_at"] is None


async def test_create_agent_with_duplicate_name_returns_409(client: AsyncClient) -> None:
    payload = {"name": "Duplicate"}
    await client.post("/api/agents", json=payload)

    response = await client.post("/api/agents", json=payload)

    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "DUPLICATE_AGENT_NAME"


async def test_create_agent_with_more_than_three_vibes_returns_422(client: AsyncClient) -> None:
    response = await client.post(
        "/api/agents", json={"name": "Too Many", "vibes": ["a", "b", "c", "d"]}
    )

    assert response.status_code == 422


async def test_create_agent_with_empty_name_returns_422(client: AsyncClient) -> None:
    response = await client.post("/api/agents", json={"name": ""})

    assert response.status_code == 422


async def test_create_agent_with_oversized_name_returns_422(client: AsyncClient) -> None:
    response = await client.post("/api/agents", json={"name": "n" * 101})

    assert response.status_code == 422


async def test_create_agent_defaults_optional_markdown_to_empty(client: AsyncClient) -> None:
    response = await client.post("/api/agents", json={"name": "Bare"})

    body = response.json()
    assert body["description"] == ""
    assert body["vibes"] == []
    assert body["soul_md"] == ""
    assert body["tools_md"] == ""


# ── GET /api/agents ───────────────────────────────────────


async def test_list_agents_returns_created_agents(client: AsyncClient) -> None:
    await client.post("/api/agents", json={"name": "First"})
    await client.post("/api/agents", json={"name": "Second"})

    response = await client.get("/api/agents")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert {a["name"] for a in body["data"]} == {"First", "Second"}


async def test_list_agents_respects_page_size(client: AsyncClient) -> None:
    for index in range(3):
        await client.post("/api/agents", json={"name": f"Agent {index}"})

    response = await client.get("/api/agents", params={"page": 1, "page_size": 2})

    assert response.status_code == 200
    assert len(response.json()["data"]) == 2


async def test_list_agents_rejects_page_size_above_the_maximum(client: AsyncClient) -> None:
    response = await client.get("/api/agents", params={"page_size": 101})

    assert response.status_code == 422


async def test_list_agents_rejects_page_below_one(client: AsyncClient) -> None:
    response = await client.get("/api/agents", params={"page": 0})

    assert response.status_code == 422


# ── GET /api/agents/tools ─────────────────────────────────


async def test_list_tools_returns_registered_builtin_tools(client: AsyncClient) -> None:
    response = await client.get("/api/agents/tools")

    assert response.status_code == 200
    body = response.json()
    names = {t["name"] for t in body["tools"]}

    assert body["total"] == len(body["tools"])
    assert body["total"] > 0
    assert "shell" in names
    assert all({"name", "description", "category", "parameters"} <= set(t) for t in body["tools"])


async def test_list_tools_can_be_filtered_by_category(client: AsyncClient) -> None:
    unfiltered = await client.get("/api/agents/tools")
    category = unfiltered.json()["tools"][0]["category"]

    filtered = await client.get("/api/agents/tools", params={"category": category})

    assert filtered.status_code == 200
    assert all(t["category"] == category for t in filtered.json()["tools"])


async def test_list_tools_with_unknown_category_returns_empty(client: AsyncClient) -> None:
    response = await client.get("/api/agents/tools", params={"category": "no-such-category"})

    assert response.status_code == 200
    assert response.json()["total"] == 0


async def test_tools_route_is_not_shadowed_by_the_agent_id_route(client: AsyncClient) -> None:
    """`/tools` is registered before `/{agent_id}`, so it must not 404 as an agent."""
    response = await client.get("/api/agents/tools")

    assert response.status_code == 200


# ── GET /api/agents/{id} ──────────────────────────────────


async def test_get_agent_returns_details(client: AsyncClient, agent: dict) -> None:
    response = await client.get(f"/api/agents/{agent['id']}")

    assert response.status_code == 200
    assert response.json()["id"] == agent["id"]


async def test_get_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/agents/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "AGENT_NOT_FOUND"


# ── PUT /api/agents/{id} ──────────────────────────────────


async def test_update_agent_applies_partial_fields(client: AsyncClient, agent: dict) -> None:
    response = await client.put(
        f"/api/agents/{agent['id']}", json={"description": "Updated description"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["description"] == "Updated description"
    assert body["name"] == agent["name"]


async def test_update_agent_can_replace_vibes(client: AsyncClient, agent: dict) -> None:
    response = await client.put(
        f"/api/agents/{agent['id']}", json={"vibes": ["bold", "fast"]}
    )

    assert response.json()["vibes"] == ["bold", "fast"]


async def test_update_agent_with_duplicate_name_returns_409(client: AsyncClient) -> None:
    first = await client.post("/api/agents", json={"name": "Owner"})
    second = await client.post("/api/agents", json={"name": "Claimer"})

    response = await client.put(
        f"/api/agents/{second.json()['id']}", json={"name": "Owner"}
    )

    assert response.status_code == 409
    assert first.json()["name"] == "Owner"


async def test_update_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.put("/api/agents/does-not-exist", json={"name": "Ghost"})

    assert response.status_code == 404


async def test_update_agent_with_too_many_vibes_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.put(
        f"/api/agents/{agent['id']}", json={"vibes": ["a", "b", "c", "d"]}
    )

    assert response.status_code == 422


# ── DELETE /api/agents/{id} ───────────────────────────────


async def test_delete_agent_removes_it(client: AsyncClient, agent: dict) -> None:
    response = await client.delete(f"/api/agents/{agent['id']}")

    assert response.status_code == 204

    follow_up = await client.get(f"/api/agents/{agent['id']}")
    assert follow_up.status_code == 404


async def test_delete_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.delete("/api/agents/does-not-exist")

    assert response.status_code == 404


# ── GET/PUT /api/agents/{id}/config ───────────────────────


async def test_get_agent_config_returns_all_seven_files(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/config")

    assert response.status_code == 200
    body = response.json()
    expected_keys = {
        "identity_md", "soul_md", "agents_md", "bootstrap_md",
        "memory_md", "tools_md", "user_md", "config_version",
    }
    assert set(body) == expected_keys


async def test_get_config_of_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/agents/does-not-exist/config")

    assert response.status_code == 404


async def test_update_agent_config_bumps_the_version(client: AsyncClient, agent: dict) -> None:
    first = await client.put(
        f"/api/agents/{agent['id']}/config", json={"identity_md": "# v2"}
    )
    second = await client.put(
        f"/api/agents/{agent['id']}/config", json={"soul_md": "# v3"}
    )

    assert first.status_code == 200
    assert first.json()["identity_md"] == "# v2"
    assert second.json()["config_version"] == first.json()["config_version"] + 1


async def test_update_agent_config_leaves_untouched_files_alone(
    client: AsyncClient, agent: dict
) -> None:
    await client.put(f"/api/agents/{agent['id']}/config", json={"identity_md": "# kept"})

    response = await client.put(
        f"/api/agents/{agent['id']}/config", json={"tools_md": "# tools"}
    )

    assert response.json()["identity_md"] == "# kept"
    assert response.json()["tools_md"] == "# tools"


async def test_update_agent_config_with_no_fields_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.put(f"/api/agents/{agent['id']}/config", json={})

    assert response.status_code == 422


async def test_update_config_of_unknown_agent_returns_404(client: AsyncClient) -> None:
    response = await client.put(
        "/api/agents/does-not-exist/config", json={"identity_md": "# x"}
    )

    assert response.status_code == 404


# ── GET /api/llm/providers ────────────────────────────────


async def test_list_llm_providers_returns_models_per_provider(client: AsyncClient) -> None:
    response = await client.get("/api/llm/providers")

    assert response.status_code == 200
    providers = response.json()

    assert len(providers) > 0
    assert all({"name", "available_models"} <= set(p) for p in providers)
    assert any(p["available_models"] for p in providers)


# ── GET /health ───────────────────────────────────────────


async def test_health_reports_ok(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ddd-python-backend"}
