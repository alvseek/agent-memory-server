"""Twin parity (SP-3 Step 4.2) — both adapters go through one MemoryService core,
so the same op over the same DB yields equivalent serialized records.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from httpx import ASGITransport

from munnin.app import build_app
from munnin.configuration.config import Config
from munnin.content.loader import ContentLoader
from tests.conftest import auth_for, bearer, mcp_for, seed_account, seed_agent, seed_login

CF = Path(__file__).resolve().parents[1] / "control-files"


def _mcp(db: Path):
    # The **real** repository on both sides. The auto-creating double would have made
    # the MCP face conjure agent rows the HTTP face refuses to, which is precisely the
    # kind of asymmetry a parity test exists to catch. Seeding the tenant is different in
    # kind: it is the account both faces act *within*, never something either creates.
    return mcp_for(db)


def _mcp_content(db: Path):
    return mcp_for(db, content=ContentLoader(CF))


def _http(db: Path) -> httpx.AsyncClient:
    seed_account(db)
    app = build_app(
        Config(db_path=db, content_root=CF, user_id="alvi"), auth=auth_for("alvi")
    )
    seed_login(db)
    return httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
    )


def _ver(resource: str) -> str:
    """The live stamp of a template — what a well-behaved writer declares."""
    return ContentLoader(CF).template_version(resource)


@pytest.mark.parametrize("create_over_http", [True, False])
async def test_episode_writes_stamp_each_entry_and_page_it(
    tmp_path: Path, monkeypatch, create_over_http: bool
) -> None:
    db = tmp_path / "stamps.db"
    seed_agent(db, "meta")
    clock = Mock()
    clock.now.return_value = datetime(2026, 11, 26, 23, 59, tzinfo=timezone.utc)
    monkeypatch.setattr("valaskjalf_memory.episode_entry.datetime", clock)
    version = _ver("episodic-entry-template")
    first = dict(agent_id="meta", title="Rolling", entry_title="First", body="body one",
                 content_summary="first summary", template_version=version)
    async with _http(db) as http, Client(_mcp_content(db)) as mcp:
        async def write(tool, args, via_http):
            if via_http:
                response = await http.post("/api/" + tool.replace("_", "-"), json=args)
                response.raise_for_status()
                return response.json()
            return (await mcp.call_tool(tool, args)).data

        created = await write("create_episode", first, create_over_http)
        old = "### 2026-11-26 23.59 UTC - First (agent: meta)\n\nbody one"
        assert created["content"] == old
        clock.now.assert_called_once_with(timezone.utc)
        clock.now.return_value = datetime(2026, 11, 27, 0, 1, tzinfo=timezone.utc)
        uid = created["uuid"]
        second = dict(uuid=uid, entry_title="Second", body="body two",
                      content_summary="second summary", template_version=version)
        updated = await write("prepend_episode_entry", second, not create_over_http)
        head = "### 2026-11-27 00.01 UTC - Second (agent: meta)\n\nbody two"
        assert updated["content"] == head + "\n\n---\n\n" + old
        assert updated["content_summary"] == "second summary"
        filters = {"agent_id": "meta", "record_type": "episode"}
        row, = (await mcp.call_tool("list_memories", filters)).data
        assert (row["uuid"], row["content_summary"]) == (uid, "second summary")
        page = (await mcp.call_tool("get_memory", {"uuid": uid, "limit": 1})).data
        assert page["blocks_total"] == 2 and page["next_cursor"] == "2026-11-26 23.59"
        assert (
            await mcp.call_tool("get_memory", {"uuid": uid, "cursor": page["next_cursor"]})
        ).data["content"] == old
        bad = await http.post(
            "/api/prepend-episode-entry", json={**second, "template_version": "old"}
        )
        assert bad.status_code == 400 and "stale" in bad.json()["detail"]
        for invalid in ("  ", "x" * 1001):
            with pytest.raises((httpx.HTTPStatusError, ToolError)):
                await write("prepend_episode_entry", {**second, "content_summary": invalid},
                            not create_over_http)
        after = (await mcp.call_tool("get_memory", {"uuid": uid})).data
        assert after["content"] == updated["content"]
        assert after["content_summary"] == "second summary"


async def test_insert_http_get_mcp(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    seed_agent(db, "meta")
    async with _http(db) as http:
        http_rec = (await http.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode", "content": "twin body", "uuid": "p1",
            "template_version": _ver("episodic-entry-template"),
        })).json()
    async with Client(_mcp(db)) as mcp:
        mcp_rec = (await mcp.call_tool("get_memory", {"uuid": "p1"})).data
    # A write result keeps the shape it had; a deliberate read now carries the page fields.
    assert mcp_rec["content"] == http_rec["content"] == "twin body"
    assert set(mcp_rec) - set(http_rec) == {
        "blocks_returned", "blocks_total", "next_cursor",
    }
    assert (mcp_rec["blocks_returned"], mcp_rec["blocks_total"]) == (1, 1)
    assert mcp_rec["next_cursor"] is None


async def test_insert_mcp_get_http(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    seed_agent(db, "meta")
    async with Client(_mcp(db)) as mcp:
        mcp_insert = (await mcp.call_tool("insert_memory", {
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "knowledge", "content": "twin2", "uuid": "p2",
        })).data
        mcp_rec = (await mcp.call_tool("get_memory", {"uuid": "p2"})).data
    async with _http(db) as http:
        http_rec = (await http.get("/api/record/p2")).json()
    assert mcp_rec == http_rec
    assert "blocks_total" not in mcp_insert
    assert http_rec["content"] == mcp_insert["content"] == "twin2"


async def test_append_http_then_multi_edit_mcp_parity(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    seed_agent(db, "meta")
    async with _http(db) as http:
        await http.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "meta", "record_type": "episode", "content": "one", "uuid": "p1",
            "template_version": _ver("episodic-entry-template"),
        })
        http_rec = (await http.post("/api/append", json={"uuid": "p1", "text": " two"})).json()
    async with Client(_mcp(db)) as mcp:
        mcp_rec = (await mcp.call_tool("multi_edit_memory_body", {"uuid": "p1", "edits": [
            {"old_string": "one", "new_string": "1"},
        ]})).data
    # both ops went through the same core over the same DB; final read is consistent
    assert http_rec["content"] == "one two"
    assert mcp_rec["content"] == "1 two"


async def test_list_agents_parity(tmp_path: Path) -> None:
    """The same expected roster as before the entity landed, reached a different way:
    name and role are columns set once at creation, not lines parsed on every call."""
    db = tmp_path / "m.db"
    seed_agent(db, "meta", name="Claude Meta", role="Meta Agent for Alvi")
    seed_agent(db, "linux")  # a real agent with no identity recorded
    async with _http(db) as http:
        http_roster = (await http.get("/api/agents")).json()
    async with Client(_mcp(db)) as mcp:
        mcp_roster = (await mcp.call_tool("list_agents", {})).data
    assert http_roster == mcp_roster
    assert http_roster == [
        {"agent_id": "linux", "name": None, "role": None},
        {"agent_id": "meta", "name": "Claude Meta", "role": "Meta Agent for Alvi"},
    ]


async def test_shared_insert_parity(tmp_path: Path) -> None:
    """A fleet insert must behave identically on both faces, and neither may need an
    agent: `scope="shared"` is the whole reason the sentinel could go."""
    db = tmp_path / "m.db"  # deliberately no agent anywhere in this store
    payload = {
        "content_summary": "a one-line summary of this record",
        "scope": "shared", "record_type": "reasoning",
        "content": "fleet pattern", "uuid": "s1",
        "template_version": _ver("reasoning-pattern-template"),
    }
    async with _http(db) as http:
        http_rec = (await http.post("/api/insert", json=payload)).json()
        http_page = (await http.get("/api/record/s1")).json()
    async with Client(_mcp(db)) as mcp:
        mcp_rec = (await mcp.call_tool("get_memory", {"uuid": "s1"})).data
    assert http_page == mcp_rec
    assert http_rec["content"] == http_page["content"] == "fleet pattern"
    assert "agent_id" not in http_rec and "agent_id" not in http_page


async def test_shared_insert_contradiction_parity(tmp_path: Path) -> None:
    """Both faces refuse the same contradiction — HTTP as a 400, MCP as a raised error —
    rather than one of them quietly picking a table."""
    db = tmp_path / "m.db"
    seed_agent(db, "meta")
    async with _http(db) as http:
        r = await http.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "scope": "shared", "agent_id": "meta",
            "record_type": "reasoning", "content": "x",
            "template_version": _ver("reasoning-pattern-template"),
        })
    assert r.status_code == 400
    assert "no agent_id" in r.json()["detail"]
    async with Client(_mcp(db)) as mcp:
        with pytest.raises(ToolError, match="no agent_id"):
            await mcp.call_tool("insert_memory", {
                "content_summary": "a one-line summary of this record",
                "scope": "shared", "agent_id": "meta",
                "record_type": "reasoning", "content": "x",
                "template_version": _ver("reasoning-pattern-template"),
            })


# --- content surface parity (SP-5): both faces serve the same composed prompts/resources ---


async def test_prompt_parity(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    expected = ContentLoader(CF).get_prompt("update-episodic")
    async with Client(_mcp_content(db)) as mcp:
        mcp_txt = (await mcp.get_prompt("update-episodic")).messages[0].content.text
    async with _http(db) as http:
        http_txt = (await http.get("/api/prompts/update-episodic")).text
    assert mcp_txt == expected == http_txt


async def test_resource_parity(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    expected = ContentLoader(CF).get_resource("episodic-entry-template")
    async with Client(_mcp_content(db)) as mcp:
        mcp_txt = (await mcp.read_resource("resource://templates/episodic-entry-template"))[0].text
    async with _http(db) as http:
        http_txt = (await http.get("/api/resources/episodic-entry-template")).text
    assert mcp_txt == expected == http_txt


async def test_script_resource_parity(tmp_path: Path) -> None:
    # an agent-facing script is served through the same surface as a template, under its own
    # URI root and the bare name on the HTTP twin
    db = tmp_path / "m.db"
    expected = ContentLoader(CF).get_resource("copy-lines")
    async with Client(_mcp_content(db)) as mcp:
        mcp_txt = (await mcp.read_resource("resource://scripts/copy-lines"))[0].text
    async with _http(db) as http:
        http_txt = (await http.get("/api/resources/copy-lines")).text
    assert mcp_txt == expected == http_txt
    assert expected.startswith("#!/bin/bash")


async def test_prompt_list_parity(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    async with Client(_mcp_content(db)) as mcp:
        mcp_names = sorted(p.name for p in await mcp.list_prompts())
    async with _http(db) as http:
        http_names = sorted((await http.get("/api/prompts")).json()["prompts"])
    assert mcp_names == http_names
    assert http_names == ContentLoader(CF).list_prompts()
    assert "list-agents" in http_names
    assert "awaken-agent" in http_names  # reaches both faces off one discovered set


async def test_read_procedure_tool_parity(tmp_path: Path) -> None:
    """The tool is a second door onto the text the Prompt and the HTTP face already serve —
    one loader behind all three, so they cannot disagree."""
    db = tmp_path / "m.db"
    expected = ContentLoader(CF).get_prompt("update-episodic")
    async with Client(_mcp_content(db)) as mcp:
        tool = (await mcp.call_tool("read_procedure", {"name": "update-episodic"})).data
        prompt = (await mcp.get_prompt("update-episodic")).messages[0].content.text
    async with _http(db) as http:
        http_txt = (await http.get("/api/prompts/update-episodic")).text
    assert tool == {"served": True, "name": "update-episodic", "content": expected}
    assert prompt == expected == http_txt


async def test_create_agent_parity(tmp_path: Path) -> None:
    """Creation over both faces. `/create-agent` is a served procedure agents follow on
    either transport, so a face that could not create one would leave the command working
    on paper and broken in practice."""
    db = tmp_path / "m.db"
    async with _http(db) as http:
        made = (await http.post("/api/agents", json={
            "agent_id": "newborn", "name": "Claude Newborn", "role": "Test Agent",
        })).json()
    assert made == {
        "agent_id": "newborn", "name": "Claude Newborn", "role": "Test Agent", "uuid": None,
    }
    async with Client(_mcp(db)) as mcp:
        roster = (await mcp.call_tool("list_agents", {})).data
    assert roster == [{"agent_id": "newborn", "name": "Claude Newborn", "role": "Test Agent"}]


async def test_create_agent_duplicate_refused_on_both_faces(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    seed_agent(db, "meta", name="Claude Meta")
    async with _http(db) as http:
        r = await http.post("/api/agents", json={"agent_id": "meta", "name": "Impostor"})
    assert r.status_code == 400
    assert "already exists" in r.json()["detail"]
    async with Client(_mcp(db)) as mcp:
        with pytest.raises(ToolError, match="already exists"):
            await mcp.call_tool("create_agent", {"agent_id": "meta", "name": "Impostor"})
        roster = (await mcp.call_tool("list_agents", {})).data
    assert roster[0]["name"] == "Claude Meta"  # neither face overwrote it


async def test_create_agent_then_insert_over_the_faces(tmp_path: Path) -> None:
    """The order `/create-agent` actually follows: make the agent, then persist identity."""
    db = tmp_path / "m.db"
    async with Client(_mcp(db)) as mcp:
        await mcp.call_tool("create_agent", {"agent_id": "newborn", "name": "Claude Newborn"})
    async with _http(db) as http:
        r = await http.post("/api/insert", json={
            "content_summary": "a one-line summary of this record",
            "agent_id": "newborn", "record_type": "identity",
            "title": "Agent Identity", "content": "**Name**: Claude Newborn", "uuid": "i1",
        })
    assert r.status_code == 200
    assert r.json()["agent_id"] == "newborn"


async def test_tool_surface_is_the_documented_size(tmp_path: Path) -> None:
    """Pinned deliberately. Tool definitions are permanent-layer — they ship on every
    single call — so the surface growing is a cost decision, not an implementation
    detail, and it should not be possible to add one without this test saying so."""
    # `help` is not a data tool but it is always present: it is the fallback for a client
    # that never shows `instructions`, so it exists whether or not content is served.
    data_tools = [
        "add_app_lesson",
        "append_memory_body",
        "archive_memories",
        "archive_memory",
        "awaken",
        "coding_reasoning",
        "create_agent",
        "create_episode",
        "create_invite",
        "delete_app_lesson",
        "edit_memory_body",
        "edit_memory_metadata",
        "get_memory",
        "grep_memories",
        "help",
        "insert_memory",
        "list_agents",
        "list_members",
        "list_memories",
        "list_tenants",
        "multi_edit_memory_body",
        "ping",
        "prepend_episode_entry",
        "prepend_memory_body",
        "read_app_profiles",
        "redeem_invite",
        "revoke_invite",
        "revoke_member",
        "search_app_profiles",
        "search_memories",
        "soft_delete_memory",
        "unarchive_memory",
        "use_tenant",
    ]
    async with Client(_mcp(tmp_path / "m.db")) as mcp:
        names = sorted(t.name for t in await mcp.list_tools())
    assert names == data_tools
    # with the framework content present, what the Prompts and Resources carry is reachable
    # a second way - through the one primitive an agent may invoke itself
    async with Client(_mcp_content(tmp_path / "m.db")) as mcp:
        names = sorted(t.name for t in await mcp.list_tools())
    assert len(names) == 40
    assert names == sorted(
        data_tools
        + [
            "list_procedures",
            "search_procedure",
            "read_procedure",
            "list_resources",
            "search_resources",
            "read_resource",
            "permanent_layer",
        ]
    )
