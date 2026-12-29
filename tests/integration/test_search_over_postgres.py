"""Integration boundary: word search and regex search on both faces, against real PostgreSQL.

**One real dependency**: PostgreSQL. The issuer, the transport and the fixture rows are the
test's own. What is real is what the SQLite tests cannot stand in for: the ranking, the
``ts_headline`` excerpt, PostgreSQL's regular expressions and its time limit.

The database is the disposable one named by ``MUNNIN_PG_TEST_URL``; the schema is reset here
so a re-run proves the same thing from clean. Never point this at a shared or production
database. The last test needs no PostgreSQL: it is the SQLite store's refusal.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from fastmcp.exceptions import ToolError
from psycopg.conninfo import conninfo_to_dict

from munnin.app import build_app
from munnin.business_services.memory_service import MemoryService
from munnin.configuration.config import Config
from munnin.data_entities.identity import Account, UserIdentity
from munnin.data_entities.memory_record import Agent, MemoryRecord, RecordType, SharedRecord
from munnin.data_repositories.postgres_identity_repository import PostgresIdentityRepository
from munnin.data_repositories.postgres_memory_repository import PostgresMemoryRepository
from tests.conftest import (
    TEST_ISSUER,
    auth_for,
    bearer,
    mcp_client_for,
    running,
    seed_agent,
    seed_login,
    token_for,
)

EMPTY = {"total": 0, "hits": []}
EPISODE = (
    "Preamble before any entry.\n"
    "### 2026-11-10 10.05 - five\n\nthe pangolin came back\n\n---\n\n"
    "### 2026-11-10 10.03 - three\n\nKeep-awake helper stops standby\n\n---\n\n"
    "### 2026-11-10 10.01 - one\n\nfirst words\n"
)


def _url() -> str:
    url = os.getenv("MUNNIN_PG_TEST_URL")
    if not url:
        pytest.skip("MUNNIN_PG_TEST_URL not set")
    assert conninfo_to_dict(url)["dbname"].startswith("pagination_qa_"), (
        "refusing to reset a schema on a database that is not a disposable test database"
    )
    return url


def _mem(uuid: str, **fields: Any) -> MemoryRecord:
    fields.setdefault("agent_id", "meta")
    fields.setdefault("record_type", RecordType.episode)
    fields.setdefault("content_summary", "a summary")
    return MemoryRecord(uuid=uuid, user_id="", **fields)


def _seed(url: str) -> None:
    with psycopg.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.commit()
    identity = PostgresIdentityRepository(url)
    for tenant in ("alvi", "interviewer"):
        identity.ensure_account(Account(user_id=tenant))
        identity.link_identity(UserIdentity(iss=TEST_ISSUER, sub=tenant, user_id=tenant))
        repo = PostgresMemoryRepository(url, user_id=tenant)
        repo.upsert_agent(Agent(user_id="", agent_id="meta", name="Meta"))
        repo.insert(
            _mem(f"{tenant[:4]}-body", title="A plain note",
                 full_content="the pangolin lives in this body", content_summary="body match",
                 modified_date="2026-01-01")
        )
    mine = PostgresMemoryRepository(url, user_id="alvi")
    mine.upsert_agent(Agent(user_id="", agent_id="writer", name="Writer"))
    for record in (
        _mem("alvi-title", title="pangolin in the title only",
             full_content="unrelated words here", content_summary="title match",
             project="munnin", modified_date="2026-01-02"),
        _mem("alvi-tag", title="Nothing relevant", tags=["pangolin", "menu-caching"],
             full_content="unrelated words too", content_summary="tag match",
             record_type=RecordType.knowledge, modified_date="2026-01-03"),
        _mem("alvi-episode", title="Rolling", full_content=EPISODE, agent_id="writer",
             content_summary="pangolin episode", modified_date="2026-01-04"),
        _mem("alvi-archived", title="Archived", full_content="pangolin archived",
             modified_date="2026-01-05"),
        _mem("alvi-deleted", title="Deleted", full_content="pangolin deleted"),
        # A project note is Hermod's, never Munnin's, whatever the search.
        _mem("alvi-note", title="pangolin project note", full_content="pangolin note",
             record_type=RecordType.knowledge, project="munnin"),
    ):
        mine.insert(record)
    mine.archive("alvi-archived")
    mine.soft_delete("alvi-deleted")
    mine.insert_shared(
        SharedRecord(
            uuid="fleet-rule", user_id="", record_type=RecordType.reasoning,
            title="Verdict First", full_content="a pangolin rule for the fleet",
            modified_date="2026-01-06",
        )
    )


def _service(url: str, tenant: str = "alvi") -> MemoryService:
    return MemoryService(PostgresMemoryRepository(url, user_id=tenant), user_id=tenant)


def _app(url: str):
    return build_app(
        Config(db_backend="postgres", db_url=url, user_id="alvi",
               content_root=Path("control-files")),
        auth=auth_for("alvi", "interviewer"),
    )


def _uuids(page: dict[str, Any]) -> list[str]:
    return [hit["uuid"] for hit in page["hits"]]


class _Faces:
    """One tool call on both faces: the MCP answer and the HTTP answer, which must agree."""

    def __init__(self, mcp: Any, http: httpx.AsyncClient) -> None:
        self._mcp = mcp
        self._http = http

    async def both(self, tool: str, **arguments: Any) -> dict[str, Any]:
        over_mcp = (await self._mcp.call_tool(tool, arguments)).data
        route = "/api/search" if tool == "search_memories" else "/api/grep"
        over_http = await self._http.get(route, params=arguments)
        assert over_http.status_code == 200, over_http.text
        assert over_http.json() == over_mcp, (tool, arguments)
        return over_mcp

    async def refused(self, tool: str, **arguments: Any) -> str:
        with pytest.raises(ToolError) as refusal:
            await self._mcp.call_tool(tool, arguments)
        route = "/api/search" if tool == "search_memories" else "/api/grep"
        over_http = await self._http.get(route, params=arguments)
        assert over_http.status_code == 400, (tool, arguments, over_http.text)
        assert over_http.json()["detail"] == str(refusal.value)
        return str(refusal.value)


def _faces(app, tenant: str = "alvi"):
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=bearer(tenant)
    )
    return http, mcp_client_for(app, token_for(tenant))


@pytest.mark.postgres
def test_search_reports_hits_with_snippets_and_never_a_body() -> None:
    url = _url()
    _seed(url)
    page = _service(url).search("pangolin")
    assert set(_uuids(page)) == {
        "alvi-body", "alvi-title", "alvi-tag", "alvi-episode", "alvi-archived", "fleet-rule",
    }
    assert page["total"] == 6
    for hit in page["hits"]:
        assert "content" not in hit and "full_content" not in hit
        assert hit["snippet"].strip()
        assert "<b>" not in hit["snippet"] and "</b>" not in hit["snippet"]
    by_uuid = {hit["uuid"]: hit for hit in page["hits"]}
    assert "pangolin" in by_uuid["alvi-body"]["snippet"]
    assert "agent_id" not in by_uuid["fleet-rule"]
    assert by_uuid["alvi-episode"]["agent_id"] == "writer"


@pytest.mark.postgres
async def test_word_search_on_both_faces() -> None:
    url = _url()
    _seed(url)
    app = _app(url)
    http, mcp = _faces(app)
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        # A question in the agent's own words: some of the words are enough.
        asked = await faces.both("search_memories", text="which note has the pangolin in its body?")
        assert asked["total"] == 6
        assert _uuids(asked)[0] == "alvi-body"
        # A hyphenated tag finds its record with and without the hyphen.
        for text in ("menu-caching", "menu caching"):
            assert _uuids(await faces.both("search_memories", text=text)) == ["alvi-tag"]
        # A shared rule is ranked with agent records, not after them.
        assert _uuids(await faces.both("search_memories", text="Verdict First"))[0] == "fleet-rule"
        # The limit cuts the hits; the total still counts them all.
        cut = await faces.both("search_memories", text="pangolin", limit=2)
        assert (cut["total"], len(cut["hits"])) == (6, 2)
        # Each filter, and two together.
        for arguments, expected in (
            ({"agent_id": "writer"}, {"alvi-episode"}),
            ({"record_type": "knowledge"}, {"alvi-tag"}),
            ({"project": "munnin"}, {"alvi-title"}),
            ({"tag": "pangolin"}, {"alvi-tag"}),
            ({"include_archived": False},
             {"alvi-body", "alvi-title", "alvi-tag", "alvi-episode", "fleet-rule"}),
            ({"agent_id": "meta", "record_type": "episode"},
             {"alvi-body", "alvi-title", "alvi-archived"}),
        ):
            page = await faces.both("search_memories", text="pangolin", **arguments)
            assert set(_uuids(page)) == expected, arguments
            assert page["total"] == len(expected), arguments
        assert await faces.both("search_memories", text="zzzznotpresent") == EMPTY


@pytest.mark.postgres
async def test_regex_search_on_both_faces() -> None:
    url = _url()
    _seed(url)
    app = _app(url)
    http, mcp = _faces(app)
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        # Several wordings at once, and where in a long episode the match is.
        page = await faces.both("grep_memories", pattern="keep-?awake|standby")
        (hit,) = page["hits"]
        assert (page["total"], hit["uuid"], hit["agent_id"]) == (1, "alvi-episode", "writer")
        assert (hit["matched_in"], hit["line"]) == ("text", "Keep-awake helper stops standby")
        assert "three" in hit["entry"] and hit["cursor"] == "2026-11-10 10.03"
        assert "content" not in hit and "full_content" not in hit
        # The cursor opens that entry.
        opened = (await mcp.call_tool("get_memory", {"uuid": hit["uuid"], "cursor": hit["cursor"],
                                                     "limit": 1})).data
        assert opened["content"].startswith("### 2026-11-10 10.03 - three")
        # Case is ignored unless asked for.
        assert await faces.both("grep_memories", pattern="KEEP-AWAKE", case_sensitive=True) == EMPTY
        assert _uuids(await faces.both("grep_memories", pattern="KEEP-AWAKE")) == ["alvi-episode"]
        # Newest change first, with the limit and the total; project notes and deleted never.
        every = await faces.both("grep_memories", pattern="pangolin")
        assert _uuids(every) == [
            "fleet-rule", "alvi-archived", "alvi-episode", "alvi-tag", "alvi-title", "alvi-body",
        ]
        cut = await faces.both("grep_memories", pattern="pangolin", limit=2)
        assert (cut["total"], _uuids(cut)) == (6, ["fleet-rule", "alvi-archived"])
        # Where it matched: a title, a tag (one per line), a summary.
        by_uuid = {hit["uuid"]: hit for hit in every["hits"]}
        assert (by_uuid["alvi-title"]["matched_in"], by_uuid["alvi-title"]["line"]) == (
            "title", "pangolin in the title only")
        assert (by_uuid["alvi-tag"]["matched_in"], by_uuid["alvi-tag"]["line"]) == (
            "tags", "pangolin")
        summary = await faces.both("grep_memories", pattern="^body match$")
        assert [(h["uuid"], h["matched_in"]) for h in summary["hits"]] == [("alvi-body", "summary")]
        # The filters narrow it as they do word search.
        narrowed = await faces.both(
            "grep_memories", pattern="pangolin", agent_id="meta", tag="pangolin"
        )
        assert _uuids(narrowed) == ["alvi-tag"]
        assert _uuids(await faces.both("grep_memories", pattern="pangolin",
                                       include_archived=False))[0] == "fleet-rule"


@pytest.mark.postgres
async def test_bad_input_is_a_clear_refusal_on_both_faces() -> None:
    url = _url()
    _seed(url)
    app = _app(url)
    http, mcp = _faces(app)
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        pattern = "(unclosed pangolin"
        message = await faces.refused("grep_memories", pattern=pattern)
        assert "parentheses" in message and pattern not in message
        assert "500" in await faces.refused("grep_memories", pattern="a" * 501)
        assert "empty" in await faces.refused("grep_memories", pattern="")
        assert "1000" in await faces.refused("search_memories", text="a" * 1001)
        for limit in (0, 101):
            for tool, first in (("search_memories", {"text": "pangolin"}),
                                ("grep_memories", {"pattern": "pangolin"})):
                assert "limit" in await faces.refused(tool, **first, limit=limit)
        assert "RecordType" in await faces.refused(
            "search_memories", text="pangolin", record_type="nonsense"
        )


@pytest.mark.postgres
async def test_a_slow_pattern_is_stopped_with_a_clear_refusal() -> None:
    url = _url()
    _seed(url)
    PostgresMemoryRepository(url, user_id="alvi").insert(
        _mem("alvi-slow", title="slow", full_content="ab" * 500 + "c")
    )
    app = _app(url)
    http, mcp = _faces(app)
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        pattern = r"(.*)(.*)(.*)\3\2\1$"
        message = await faces.refused("grep_memories", pattern=pattern)
        assert "longer than 3 seconds" in message and pattern not in message
        # The faces answer normally afterwards.
        assert _uuids(await faces.both("grep_memories", pattern="^slow$")) == ["alvi-slow"]


@pytest.mark.postgres
async def test_neither_search_crosses_an_account_boundary() -> None:
    url = _url()
    _seed(url)
    app = _app(url)
    http, mcp = _faces(app, "interviewer")
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        for tool, first in (("search_memories", {"text": "pangolin"}),
                            ("grep_memories", {"pattern": "pangolin"})):
            page = await faces.both(tool, **first)
            assert _uuids(page) == ["inte-body"], tool
            assert page["hits"][0]["agent_id"] == "meta"
            assert await faces.both(tool, **first, agent_id="writer") == EMPTY


async def test_the_sqlite_store_refuses_filters_and_patterns_on_both_faces(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    seed_agent(db, "meta")
    seed_login(db)
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    http, mcp = _faces(app)
    async with running(app), http, mcp:
        faces = _Faces(mcp, http)
        assert await faces.both("search_memories", text="pangolin", limit=5) == EMPTY
        assert "PostgreSQL" in await faces.refused("search_memories", text="x", tag="deploy")
        assert "PostgreSQL" in await faces.refused("grep_memories", pattern="x")
