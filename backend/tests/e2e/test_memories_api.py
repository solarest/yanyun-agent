"""E2E coverage for /api/agents/{agent_id}/memories."""

from httpx import AsyncClient


async def create_memory(
    client: AsyncClient, agent_id: str, content: str, **overrides: object
) -> dict:
    payload = {"content": content, **overrides}
    response = await client.post(f"/api/agents/{agent_id}/memories", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# ── POST memories ─────────────────────────────────────────


async def test_create_memory_returns_the_entry(client: AsyncClient, agent: dict) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories",
        json={
            "content": "User prefers dark mode",
            "category": "preference",
            "tags": ["ui"],
            "importance": 0.8,
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["content"] == "User prefers dark mode"
    assert body["category"] == "preference"
    assert body["tags"] == ["ui"]
    assert body["importance"] == 0.8
    assert body["agent_id"] == agent["id"]
    assert body["access_count"] == 0


async def test_create_memory_applies_defaults(client: AsyncClient, agent: dict) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories", json={"content": "bare"}
    )

    body = response.json()
    assert body["category"] == "general"
    assert body["tags"] == []
    assert body["importance"] == 0.5


async def test_create_memory_with_empty_content_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories", json={"content": ""}
    )

    assert response.status_code == 422


async def test_create_memory_with_importance_above_one_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories", json={"content": "x", "importance": 1.5}
    )

    assert response.status_code == 422


async def test_create_memory_with_negative_importance_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories", json={"content": "x", "importance": -0.1}
    )

    assert response.status_code == 422


# ── GET memories ──────────────────────────────────────────


async def test_list_memories_returns_entries(client: AsyncClient, agent: dict) -> None:
    await create_memory(client, agent["id"], "one")
    await create_memory(client, agent["id"], "two")

    response = await client.get(f"/api/agents/{agent['id']}/memories")

    assert response.status_code == 200
    assert response.json()["total"] == 2


async def test_list_memories_is_empty_for_a_new_agent(client: AsyncClient, agent: dict) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/memories")

    assert response.json() == {"data": [], "total": 0}


async def test_list_memories_respects_page_size(client: AsyncClient, agent: dict) -> None:
    for index in range(3):
        await create_memory(client, agent["id"], f"entry {index}")

    response = await client.get(
        f"/api/agents/{agent['id']}/memories", params={"page_size": 2}
    )

    assert len(response.json()["data"]) == 2


# ── POST /search ──────────────────────────────────────────


async def test_search_memories_matches_query_text(client: AsyncClient, agent: dict) -> None:
    await create_memory(client, agent["id"], "prefers dark mode")
    await create_memory(client, agent["id"], "likes spicy food")

    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"query": "dark mode"}
    )

    assert response.status_code == 200
    results = response.json()
    assert len(results) == 1
    assert results[0]["content"] == "prefers dark mode"
    assert results[0]["score"] > 0


async def test_search_memories_returns_empty_for_no_match(
    client: AsyncClient, agent: dict
) -> None:
    await create_memory(client, agent["id"], "something else")

    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"query": "zzzz"}
    )

    assert response.json() == []


async def test_search_memories_filters_by_category(client: AsyncClient, agent: dict) -> None:
    await create_memory(client, agent["id"], "alpha", category="preference")
    await create_memory(client, agent["id"], "beta", category="fact")

    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"category": "fact"}
    )

    assert [r["content"] for r in response.json()] == ["beta"]


async def test_search_memories_filters_by_min_importance(
    client: AsyncClient, agent: dict
) -> None:
    await create_memory(client, agent["id"], "low", importance=0.2)
    await create_memory(client, agent["id"], "high", importance=0.9)

    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"min_importance": 0.5}
    )

    assert [r["content"] for r in response.json()] == ["high"]


async def test_search_memories_respects_limit(client: AsyncClient, agent: dict) -> None:
    for index in range(5):
        await create_memory(client, agent["id"], f"note {index}")

    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"limit": 2}
    )

    assert len(response.json()) == 2


async def test_search_memories_with_limit_above_maximum_returns_422(
    client: AsyncClient, agent: dict
) -> None:
    response = await client.post(
        f"/api/agents/{agent['id']}/memories/search", json={"limit": 51}
    )

    assert response.status_code == 422


# ── GET / PUT / DELETE single memory ──────────────────────


async def test_get_memory_returns_details(client: AsyncClient, agent: dict) -> None:
    created = await create_memory(client, agent["id"], "findable")

    response = await client.get(f"/api/agents/{agent['id']}/memories/{created['id']}")

    assert response.status_code == 200
    assert response.json()["content"] == "findable"


async def test_get_unknown_memory_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.get(f"/api/agents/{agent['id']}/memories/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "MEMORY_NOT_FOUND"


async def test_update_memory_changes_fields(client: AsyncClient, agent: dict) -> None:
    created = await create_memory(client, agent["id"], "original")

    response = await client.put(
        f"/api/agents/{agent['id']}/memories/{created['id']}",
        json={"content": "revised", "importance": 0.9},
    )

    assert response.status_code == 200
    assert response.json()["content"] == "revised"
    assert response.json()["importance"] == 0.9


async def test_update_unknown_memory_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.put(
        f"/api/agents/{agent['id']}/memories/does-not-exist", json={"content": "x"}
    )

    assert response.status_code == 404


async def test_delete_memory_removes_it(client: AsyncClient, agent: dict) -> None:
    created = await create_memory(client, agent["id"], "temporary")

    response = await client.delete(f"/api/agents/{agent['id']}/memories/{created['id']}")

    assert response.status_code == 204

    follow_up = await client.get(f"/api/agents/{agent['id']}/memories/{created['id']}")
    assert follow_up.status_code == 404


async def test_delete_unknown_memory_returns_404(client: AsyncClient, agent: dict) -> None:
    response = await client.delete(f"/api/agents/{agent['id']}/memories/does-not-exist")

    assert response.status_code == 404
