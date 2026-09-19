"""Harness smoke test: proves isolation works before the full suite runs."""

from httpx import AsyncClient


async def test_health_returns_ok(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_database_is_isolated_from_the_real_app_db(
    client: AsyncClient, db_path: str
) -> None:
    """Writes must land in the temp DB, leaving backend/app.db untouched."""
    from sqlalchemy import text

    from src.infrastructure.database import session as db_session

    await client.post("/api/agents", json={"name": "Isolation Probe"})

    async with db_session.AsyncSessionLocal() as db:
        rows = (await db.execute(text("SELECT COUNT(*) FROM agents"))).scalar()

    assert rows == 1
    assert str(db_session.sync_engine.url.database) == db_path
