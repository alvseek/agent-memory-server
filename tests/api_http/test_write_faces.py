"""HTTP face â€” full /api/* read/write surface (SP-3 Step 2.1).

ASGI in-process via httpx; the whole DI graph is built by build_app over a temp DB.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport

from munnin.api_http.api import EditMetadataBody, InsertBody
from munnin.app import build_app
from munnin.configuration.config import Config
from munnin.content.loader import ContentLoader
from tests.conftest import auth_for, bearer, seed_agent, seed_login

CF = Path(__file__).resolve().parents[2] / "control-files"


def _ver(resource: str) -> str:
    """The live stamp of a template â€” what a well-behaved writer declares."""
    return ContentLoader(CF).template_version(resource)


def _client(tmp_path: Path) -> httpx.AsyncClient:
    db = tmp_path / "m.db"
    # `meta` has to exist before its memory can be written â€” the foreign key is the
    # point of the entity, and these tests go through the real repository.
    seed_agent(db, "meta", name="Claude Meta", role="Meta Agent")
    app = build_app(
        Config(db_path=db, content_root=CF, user_id="alvi"), auth=auth_for("alvi")
    )
    seed_login(db)
    return httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
    )


async def test_insert_get_round_trip(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post(
            "/api/insert",
            json={
                "content_summary": "a one-line summary of this record",
                "agent_id": "meta", "record_type": "episode", "content": "body", "uuid": "e1",
                  "template_version": _ver("episodic-entry-template")},
        )
        assert r.status_code == 200
        assert r.json()["uuid"] == "e1"

        g = await c.get("/api/record/e1")
        assert g.status_code == 200
        assert g.json()["content"] == "body"


async def test_get_missing_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        assert (await c.get("/api/record/fedcba")).status_code == 404


async def test_edit_and_query(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "knowledge",
                                          "content": "hello world", "uuid": "k1",
                                          "template_version": _ver("knowledge-file-template")})
        e = await c.post("/api/edit", json={"uuid": "k1", "old_string": "world",
                                            "new_string": "there"})
        assert e.status_code == 200
        assert e.json()["content"] == "hello there"

        q = await c.get("/api/query", params={"agent_id": "meta", "record_type": "knowledge"})
        assert [row["uuid"] for row in q.json()] == ["k1"]


async def test_archive_then_search(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "knowledge",
                                          "content": "findable token", "uuid": "k1",
                                          "template_version": _ver("knowledge-file-template")})
        a = await c.post("/api/archive", json={"uuid": "k1"})
        assert a.json() == {"uuid": "k1", "status": "archived"}
        assert (await c.get("/api/query", params={"agent_id": "meta"})).json() == []
        s = await c.get("/api/search", params={"text": "findable"})
        assert [row["uuid"] for row in s.json()["hits"]] == ["k1"]


async def test_soft_delete_then_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "knowledge",
                                          "content": "x", "uuid": "k1",
                                          "template_version": _ver("knowledge-file-template")})
        await c.post("/api/soft-delete", json={"uuid": "k1"})
        assert (await c.get("/api/record/k1")).status_code == 404


async def test_append_prepend_faces(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode",
                                          "content": "mid", "uuid": "e1",
                                          "template_version": _ver("episodic-entry-template")})
        a = await c.post("/api/append", json={"uuid": "e1", "text": " end"})
        assert a.status_code == 200
        assert a.json()["content"] == "mid end"
        p = await c.post("/api/prepend", json={"uuid": "e1", "text": "start "})
        assert p.json()["content"] == "start mid end"


async def test_multi_edit_face_atomic(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode",
                                          "content": "one two", "uuid": "e1",
                                          "template_version": _ver("episodic-entry-template")})
        ok = await c.post("/api/multi-edit", json={"uuid": "e1", "edits": [
            {"old_string": "one", "new_string": "1"},
            {"old_string": "two", "new_string": "2"},
        ]})
        assert ok.status_code == 200
        assert ok.json()["content"] == "1 2"
        # a failing edit â†’ 400 and nothing written
        bad = await c.post("/api/multi-edit", json={"uuid": "e1", "edits": [
            {"old_string": "1", "new_string": "X"},
            {"old_string": "nope", "new_string": "Y"},
        ]})
        assert bad.status_code == 400
        assert (await c.get("/api/record/e1")).json()["content"] == "1 2"  # unchanged


async def test_append_missing_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/append", json={"uuid": "fedcba", "text": "x"})
        assert r.status_code == 404


async def test_insert_bad_record_type_400(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "bogus",
                                              "content": "x"})
        assert r.status_code == 400


async def test_edit_missing_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/edit", json={"uuid": "fedcba", "old_string": "a", "new_string": "b"})
        assert r.status_code == 404


async def test_insert_without_template_version_400(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode",
                                              "content": "x"})
        assert r.status_code == 400
        assert "template_version is required" in r.json()["detail"]


async def test_insert_stale_template_version_400(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode",
                                              "content": "x",
                                              "template_version": "2000-01-01-00-00"})
        assert r.status_code == 400
        assert "stale template" in r.json()["detail"]


@pytest.mark.parametrize("scope", ["agent", "shared"])
async def test_edit_metadata_over_the_http_face(tmp_path: Path, scope: str) -> None:
    """The second face carries the same op: omitted keeps, `clearing` removes, `tags=[]`
    empties, and the refusals keep their status codes (400 for a bad request, 404 for a
    record this tenant cannot reach)."""
    async with _client(tmp_path) as c:
        await c.post(
            "/api/insert",
            json={
                "content_summary": "first summary",
                "scope": scope, "agent_id": "meta" if scope == "agent" else None,
                "record_type": "knowledge", "content": "the body",
                "uuid": "k1", "title": "before", "tags": ["a"], "project": "hermod-server",
                "template_version": _ver("knowledge-file-template")},
        )
        r = await c.post(
            "/api/edit-metadata", json={"uuid": "k1", "content_summary": "second summary"}
        )
        assert r.status_code == 200
        assert r.json()["content_summary"] == "second summary"
        assert "content" not in r.json()
        assert "full_content" not in r.json()
        assert ("agent_id" in r.json()) == (scope == "agent")
        body = await c.get("/api/record/k1")
        assert body.status_code == 200
        assert body.json()["content"] == "the body"
        assert r.json()["title"] == "before"  # omitted, so untouched
        cleared = await c.post(
            "/api/edit-metadata", json={"uuid": "k1", "clearing": ["project"], "tags": []}
        )
        assert cleared.json()["project"] is None
        assert cleared.json()["tags"] == []
        assert "content" not in cleared.json()
        empty_change = await c.post("/api/edit-metadata", json={"uuid": "k1"})
        assert empty_change.status_code == 400
        absent = await c.post("/api/edit-metadata", json={"uuid": "fedcba", "title": "t"})
        assert absent.status_code == 404


async def test_a_write_body_refuses_a_field_it_does_not_take(tmp_path: Path) -> None:
    """Pydantic ignores unknown keys by default, so without this a caller still sending
    `content_summary` to `/api/edit` â€” the argument that op no longer takes â€” would get a
    200 and no change, which is exactly the silent no-op this change exists to remove. The
    mistake is a 422 naming the field instead. The MCP face cannot match: the transport
    drops an undeclared argument before the server sees it."""
    async with _client(tmp_path) as c:
        stale = await c.post("/api/edit", json={
            "uuid": "k1", "old_string": "a", "new_string": "b",
            "content_summary": "no longer an argument here"})
        assert stale.status_code == 422
        typo = await c.post("/api/edit-metadata", json={"uuid": "k1", "titel": "typo"})
        assert typo.status_code == 422


async def test_archive_memories_scans_then_applies_then_unarchives(tmp_path: Path) -> None:
    """The route's whole cycle on one fixture: dry run reads, apply writes the tagged set,
    unarchive puts it back."""
    db = tmp_path / "m.db"
    async with _client(tmp_path) as c:
        for uid in ("e1", "e2"):
            ins = await c.post(
                "/api/insert",
                json={
                    "content_summary": "a one-line summary of this record",
                    "agent_id": "meta",
                    "record_type": "episode",
                    "content": "body",
                    "uuid": uid,
                    "title": f"proj-theme-{uid}",
                    "project": "proj",
                    "template_version": _ver("episodic-entry-template"),
                },
            )
            assert ins.status_code == 200, ins.text
        # Backdate directly: the API stamps dates, and the rule needs an older row.
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE memory_record SET created_date='2026-01-01', "
                "modified_date='2026-01-01' WHERE uuid='e1'"
            )
            conn.execute(
                "UPDATE memory_record SET created_date='2026-06-01', "
                "modified_date='2026-06-01' WHERE uuid='e2'"
            )
        tagged = await c.post("/api/edit-metadata", json={"uuid": "e1", "tags": ["finished"]})
        assert tagged.status_code == 200, tagged.text

        dry = await c.post("/api/archive-memories", json={"agent_id": "meta", "days": 30})
        assert dry.status_code == 200, dry.text
        assert dry.json()["applied"] is False
        assert [r["uuid"] for r in dry.json()["auto"]] == ["e1"]
        assert (await c.get("/api/record/e1")).json()["archived_date"] is None

        applied = await c.post(
            "/api/archive-memories", json={"agent_id": "meta", "days": 30, "apply": True}
        )
        assert applied.json()["archived"] == ["e1"]
        assert (await c.get("/api/record/e1")).json()["archived_date"] is not None

        back = await c.post("/api/unarchive", json={"uuid": "e1"})
        assert back.json() == {"uuid": "e1", "status": "active"}
        assert (await c.get("/api/record/e1")).json()["archived_date"] is None


async def test_archive_memories_rejects_a_bad_window(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        r = await c.post("/api/archive-memories", json={"agent_id": "meta", "days": 0})
        assert r.status_code == 400


async def test_unarchive_of_a_missing_record_is_404(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        assert (await c.post("/api/unarchive", json={"uuid": "fedcba"})).status_code == 404


async def test_summary_length_limit_over_http(tmp_path: Path) -> None:
    async with _client(tmp_path) as c:
        payload = {
            "agent_id": "meta", "record_type": "knowledge", "content": "body",
            "uuid": "bounded-summary", "content_summary": "界" * 1000,
            "template_version": _ver("knowledge-file-template"),
        }
        assert (await c.post("/api/insert", json=payload)).status_code == 200
        for route, body in (
            ("/api/insert", {**payload, "content_summary": "界" * 1001}),
            ("/api/edit-metadata", {
                "uuid": "bounded-summary", "content_summary": "界" * 1001,
                "title": "must not change",
            }),
        ):
            rejected = await c.post(route, json=body)
            assert rejected.status_code == 400
            assert "at most 1000 characters; received 1001 characters" in rejected.json()["detail"]
        stored = (await c.get("/api/record/bounded-summary")).json()
        assert stored["content_summary"] == "界" * 1000
        assert stored["title"] is None
        updated = await c.post("/api/edit-metadata", json={
            "uuid": "bounded-summary", "content_summary": "😀" * 1000,
        })
        assert updated.status_code == 200
        assert updated.json()["content_summary"] == "😀" * 1000
        for model in (InsertBody, EditMetadataBody):
            assert "1000 Unicode characters" in model.model_json_schema()["properties"][
                "content_summary"
            ][
                "description"
            ]
