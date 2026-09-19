"""E2E coverage for /api/skills, exercising real ZIP uploads against temp storage."""

import io
import zipfile

from httpx import AsyncClient


def make_skill_zip(title: str, description: str = "A test skill.") -> bytes:
    """Build an in-memory ZIP containing the SKILL.md the upload service expects."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("SKILL.md", f"# {title}\n\n{description}\n")
    return buffer.getvalue()


def make_zip_without_skill_md() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("README.md", "# Not a skill\n")
    return buffer.getvalue()


async def upload(client: AsyncClient, title: str) -> dict:
    response = await client.post(
        "/api/skills/upload",
        files={"file": ("skill.zip", make_skill_zip(title), "application/zip")},
    )
    assert response.status_code == 201, response.text
    return response.json()


# ── POST /api/skills/upload ───────────────────────────────


async def test_upload_skill_parses_name_and_description(client: AsyncClient) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={
            "file": (
                "skill.zip",
                make_skill_zip("Deploy Helper", "Deploys to production."),
                "application/zip",
            )
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Deploy Helper"
    assert body["description"] == "Deploys to production."
    assert body["enabled"] is True
    assert body["category"] == "general"


async def test_upload_skill_writes_files_to_temp_storage(
    client: AsyncClient, isolated_disk: dict[str, str]
) -> None:
    import os

    body = await upload(client, "Stored Skill")

    stored = os.path.join(isolated_disk["skills"], body["file_path"])
    assert os.path.isdir(stored)
    assert "SKILL.md" in os.listdir(stored)


async def test_upload_with_duplicate_name_returns_400(client: AsyncClient) -> None:
    await upload(client, "Repeated")

    response = await client.post(
        "/api/skills/upload",
        files={"file": ("s.zip", make_skill_zip("Repeated"), "application/zip")},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "UPLOAD_FAILED"


async def test_upload_with_non_zip_content_type_returns_400(client: AsyncClient) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={"file": ("skill.txt", b"# not a zip", "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"]["code"] == "INVALID_FILE_TYPE"


async def test_upload_without_skill_md_returns_400(client: AsyncClient) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={"file": ("s.zip", make_zip_without_skill_md(), "application/zip")},
    )

    assert response.status_code == 400


async def test_upload_with_corrupt_bytes_returns_400(client: AsyncClient) -> None:
    response = await client.post(
        "/api/skills/upload",
        files={"file": ("s.zip", b"definitely not a zip archive", "application/zip")},
    )

    assert response.status_code == 400


# ── PUT /api/skills/{id}/upload ───────────────────────────


async def test_reupload_updates_the_skill_content(client: AsyncClient) -> None:
    created = await upload(client, "Versioned")

    response = await client.put(
        f"/api/skills/{created['id']}/upload",
        files={
            "file": (
                "s.zip",
                make_skill_zip("Versioned", "Updated description."),
                "application/zip",
            )
        },
    )

    assert response.status_code == 200
    assert response.json()["description"] == "Updated description."


async def test_reupload_unknown_skill_returns_404(client: AsyncClient) -> None:
    response = await client.put(
        "/api/skills/does-not-exist/upload",
        files={"file": ("s.zip", make_skill_zip("Ghost"), "application/zip")},
    )

    assert response.status_code == 404


# ── GET /api/skills ───────────────────────────────────────


async def test_list_skills_returns_uploaded_skills(client: AsyncClient) -> None:
    await upload(client, "First")
    await upload(client, "Second")

    response = await client.get("/api/skills")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert {s["name"] for s in body["data"]} == {"First", "Second"}


async def test_list_skills_filters_by_enabled(client: AsyncClient) -> None:
    created = await upload(client, "Toggled")
    await client.patch(f"/api/skills/{created['id']}/toggle")

    enabled_only = await client.get("/api/skills", params={"enabled": "true"})
    disabled_only = await client.get("/api/skills", params={"enabled": "false"})

    assert enabled_only.json()["total"] == 0
    assert disabled_only.json()["total"] == 1


async def test_list_skills_filters_by_category(client: AsyncClient) -> None:
    await upload(client, "General One")

    matching = await client.get("/api/skills", params={"category": "general"})
    other = await client.get("/api/skills", params={"category": "nope"})

    assert matching.json()["total"] == 1
    assert other.json()["total"] == 0


async def test_list_skills_respects_page_size(client: AsyncClient) -> None:
    for index in range(3):
        await upload(client, f"Paged {index}")

    response = await client.get("/api/skills", params={"page_size": 2})

    assert len(response.json()["data"]) == 2


async def test_list_skills_rejects_invalid_page(client: AsyncClient) -> None:
    response = await client.get("/api/skills", params={"page": 0})

    assert response.status_code == 422


# ── GET /api/skills/enabled ───────────────────────────────


async def test_list_enabled_skills_excludes_disabled(client: AsyncClient) -> None:
    kept = await upload(client, "Kept")
    dropped = await upload(client, "Dropped")
    await client.patch(f"/api/skills/{dropped['id']}/toggle")

    response = await client.get("/api/skills/enabled")

    assert response.status_code == 200
    names = {s["name"] for s in response.json()["data"]}
    assert names == {"Kept"}
    assert kept["id"] in {s["id"] for s in response.json()["data"]}


# ── GET /api/skills/{id} ──────────────────────────────────


async def test_get_skill_returns_details(client: AsyncClient) -> None:
    created = await upload(client, "Detailed")

    response = await client.get(f"/api/skills/{created['id']}")

    assert response.status_code == 200
    assert response.json()["content"].startswith("# Detailed")


async def test_get_unknown_skill_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/skills/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"]["error"]["code"] == "SKILL_NOT_FOUND"


async def test_enabled_route_is_not_shadowed_by_skill_id(client: AsyncClient) -> None:
    response = await client.get("/api/skills/enabled")

    assert response.status_code == 200


# ── PATCH /api/skills/{id}/toggle ─────────────────────────


async def test_toggle_skill_flips_enabled_state(client: AsyncClient) -> None:
    created = await upload(client, "Flippable")

    first = await client.patch(f"/api/skills/{created['id']}/toggle")
    second = await client.patch(f"/api/skills/{created['id']}/toggle")

    assert first.json()["enabled"] is False
    assert second.json()["enabled"] is True


async def test_toggle_unknown_skill_returns_404(client: AsyncClient) -> None:
    response = await client.patch("/api/skills/does-not-exist/toggle")

    assert response.status_code == 404


# ── DELETE /api/skills/{id} ───────────────────────────────


async def test_delete_skill_removes_it_and_its_files(
    client: AsyncClient, isolated_disk: dict[str, str]
) -> None:
    import os

    created = await upload(client, "Disposable")
    stored = os.path.join(isolated_disk["skills"], created["file_path"])
    assert os.path.isdir(stored)

    response = await client.delete(f"/api/skills/{created['id']}")

    assert response.status_code == 204
    assert not os.path.exists(stored)
    assert (await client.get(f"/api/skills/{created['id']}")).status_code == 404


async def test_delete_unknown_skill_returns_404(client: AsyncClient) -> None:
    response = await client.delete("/api/skills/does-not-exist")

    assert response.status_code == 404
