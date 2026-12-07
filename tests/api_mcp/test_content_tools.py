"""MCP face — the framework content as tools: list/read procedures and resources.

The Prompt and Resource primitives carry the same content, but a Prompt is user-invoked
and a Resource client-attached; the tools are the door an agent can open itself.
"""

from __future__ import annotations

from pathlib import Path

from fastmcp import Client

from munnin.api_mcp.server import INSTRUCTIONS
from munnin.content.loader import ContentLoader
from munnin.data_entities.memory_record import RecordType, SharedRecord
from munnin.data_repositories.sqlite_memory_repository import SqliteMemoryRepository
from tests.conftest import mcp_for

CF = Path(__file__).resolve().parents[2] / "control-files"


def _mcp(tmp_path: Path):
    return mcp_for(tmp_path / "m.db", content=ContentLoader(CF))


async def test_content_tools_present_only_with_content(tmp_path: Path) -> None:
    async with Client(mcp_for(tmp_path / "m.db")) as client:
        bare = {t.name for t in await client.list_tools()}
    async with Client(_mcp(tmp_path)) as client:
        full = {t.name for t in await client.list_tools()}
    content_tools = {
        "list_procedures",
        "search_procedure",
        "read_procedure",
        "list_resources",
        "search_resources",
        "read_resource",
        "permanent_layer",
    }
    assert not (content_tools & bare)
    assert content_tools <= full
    assert "help" in bare and "help" in full  # the one door that is always there


async def test_initialize_carries_the_instructions(tmp_path: Path) -> None:
    """What a client is told before it calls anything — returned by the handshake itself,
    byte for byte the constant, so a stranger can act with no other reading."""
    async with Client(_mcp(tmp_path)) as client:
        result = client.initialize_result
    assert result is not None
    assert result.instructions == INSTRUCTIONS
    # permanent-layer text, re-sent on every call of every session: a budget, not a manual
    assert len(result.instructions) <= 1_000


async def test_help_is_the_instructions_plus_the_menu(tmp_path: Path) -> None:
    async with Client(_mcp(tmp_path)) as client:
        out = (await client.call_tool("help", {})).data
        rows = (await client.call_tool("list_procedures", {})).data
    assert out["instructions"] == INSTRUCTIONS
    assert out["procedures"] == rows  # one row-builder behind both
    # Derived from the loader, never counted: a typed number here is verified by nothing
    assert [r["name"] for r in out["procedures"]] == ContentLoader(CF).list_prompts()


async def test_help_answers_without_served_content(tmp_path: Path) -> None:
    # a server built with no framework content still says what it is; the menu is empty
    async with Client(mcp_for(tmp_path / "m.db")) as client:
        out = (await client.call_tool("help", {})).data
    assert out["instructions"] == INSTRUCTIONS
    assert out["procedures"] == []
    # The declaration pair is this server's own answer about itself, so it survives with no
    # framework content at all: a client can still declare how it reaches the core.
    assert out["access"] == "mcp"
    assert out["endpoint"] is None  # built without an endpoint here


async def test_help_reports_the_endpoint_it_is_served_at(tmp_path: Path) -> None:
    """``register-core-access`` reads both values off this call, so the endpoint has to be
    the address the face is actually mounted at — derived from the instance's public base
    URL rather than typed by whoever wrote the procedure."""
    mcp = mcp_for(
        tmp_path / "m.db",
        content=ContentLoader(CF),
        endpoint="https://munnin.lok.quest/mcp",
    )
    async with Client(mcp) as client:
        out = (await client.call_tool("help", {})).data
    assert out["access"] == "mcp"
    assert out["endpoint"] == "https://munnin.lok.quest/mcp"


async def test_list_procedures_carries_name_title_and_purpose(tmp_path: Path) -> None:
    async with Client(_mcp(tmp_path)) as client:
        rows = (await client.call_tool("list_procedures", {})).data
    by_name = {r["name"]: r for r in rows}
    assert sorted(by_name) == ContentLoader(CF).list_prompts()
    assert by_name["awaken-agent"] == {
        "name": "awaken-agent",
        "title": "Awaken Agent",
        "description": (
            "Load an agent's profile, start fresh with reasoning, or resume with recent history. "
            "Read with read_procedure and follow its steps; "
            "fetching the instructions does not execute them."
        ),
    }
    assert "wait-options" in by_name  # served with no list naming it
    assert "push-memory" not in by_name  # excluded by policy
    # a menu is only readable if its rows differ — the property, not the population
    assert len({r["description"] for r in rows}) == len(rows)


async def test_read_procedure_composes_for_the_db_backend(tmp_path: Path) -> None:
    async with Client(_mcp(tmp_path)) as client:
        out = (await client.call_tool("read_procedure", {"name": "update-episodic"})).data
    assert out["served"] is True
    assert out["name"] == "update-episodic"
    assert "create_episode(" in out["content"] and "prepend_episode_entry(" in out["content"]
    assert "MOVE-TO-TODAY" not in out["content"]  # markdown mechanics never reach the wire


async def test_read_procedure_fills_the_argument(tmp_path: Path) -> None:
    async with Client(_mcp(tmp_path)) as client:
        bare = (await client.call_tool("read_procedure", {"name": "awaken-agent"})).data
        filled = (
            await client.call_tool(
                "read_procedure", {"name": "awaken-agent", "argument": "software-architect"}
            )
        ).data
    assert "$ARGUMENTS" in bare["content"]
    assert "$ARGUMENTS" not in filled["content"]
    assert "software-architect" in filled["content"]


async def test_awakening_carries_the_resolution_rule(tmp_path: Path) -> None:
    """The rule that turns "execute `/wrap-up`" into read_procedure("wrap-up") rides in the
    awakening procedure's db mechanics — every agent that awakens has it, and no
    markdown-side command ever carries it."""
    async with Client(_mcp(tmp_path)) as client:
        out = (await client.call_tool("read_procedure", {"name": "awaken-agent"})).data
    assert "read_procedure(name, argument)" in out["content"]
    assert "read_resource(stem)" in out["content"]
    assert "isn't served, report that" in out["content"]


async def test_unserved_procedure_is_an_answer_not_an_error(tmp_path: Path) -> None:
    # the caller is an agent typing whatever a procedure told it to type: an unknown name
    # gets an answer that points at the listing, not a raised error
    async with Client(_mcp(tmp_path)) as client:
        out = (await client.call_tool("read_procedure", {"name": "high-wizard"})).data
    assert out["served"] is False
    assert out["name"] == "high-wizard"
    assert "list_procedures()" in out["note"]


async def test_resources_as_tools(tmp_path: Path) -> None:
    async with Client(_mcp(tmp_path)) as client:
        rows = (await client.call_tool("list_resources", {})).data
        body = (
            await client.call_tool("read_resource", {"name": "reasoning-pattern-template"})
        ).data
        script = (await client.call_tool("read_resource", {"name": "copy-lines"})).data
        missing = (
            await client.call_tool("read_resource", {"name": "episodic-memory-template"})
        ).data
    assert {r["name"] for r in rows} == {
        "episodic-entry-template",
        "emotional-moment-template",
        "knowledge-file-template",
        "reasoning-pattern-template",
        "copy-lines",
    }
    assert all(r["title"] and r["description"] for r in rows)
    assert body["served"] is True
    assert "Reasoning Pattern Template" in body["content"]
    # an agent-facing script is served verbatim through the same door as a template
    assert script["served"] is True
    assert script["content"].startswith("#!/bin/bash")
    assert "copy-lines.sh" in script["content"]
    # the markdown scaffold is excluded from the resource surface on every door
    assert missing == {
        "served": False,
        "name": "episodic-memory-template",
        "note": (
            "no served resource named 'episodic-memory-template'; "
            "call list_resources() to see what is"
        ),
    }


async def test_native_and_tool_discovery_share_descriptions(tmp_path: Path) -> None:
    loader = ContentLoader(CF)
    async with Client(_mcp(tmp_path)) as client:
        prompts = await client.list_prompts()
        resources = await client.list_resources()
        procedures = (await client.call_tool("list_procedures")).data
        templates = (await client.call_tool("list_resources")).data
    procedure_rows = {row["name"]: row for row in procedures}
    resource_rows = {row["name"]: row for row in templates}
    assert set(procedure_rows) == {prompt.name for prompt in prompts}
    assert set(resource_rows) == {resource.name for resource in resources}
    for prompt in prompts:
        assert prompt.description == procedure_rows[prompt.name]["description"]
        assert "does not execute" in prompt.description
        expected = loader.argument_prompt(prompt.name)
        arguments = prompt.arguments or []
        assert len(arguments) == (1 if expected else 0)
        for argument in arguments:
            assert argument.name == expected[0]
            assert expected[1] in argument.description
            assert "$ARGUMENTS" in argument.description
            assert not argument.required
    for resource in resources:
        assert resource.description == resource_rows[resource.name]["description"]
        if loader.is_script(resource.name):
            assert "does not save or execute" in resource.description
        else:
            assert "do not store the stamp" in resource.description


async def test_permanent_layer_projects_the_store_per_tenant(tmp_path: Path) -> None:
    """The pushed slice is derived from the tenant's own records: the RAS triggers, then
    one entry per reasoning rule. Nothing is read from the content tree, and a rule with
    no capsule is named rather than dropped in silence."""
    db = tmp_path / "m.db"
    mcp = _mcp(tmp_path)  # builds the face and seeds the tenant
    repo = SqliteMemoryRepository(db, user_id="alvi")
    repo.insert_shared(
        SharedRecord(
            uuid="ras-1",
            user_id="",
            record_type=RecordType.ras,
            title="Memory Recovery",
            full_content="### **MEMORY RECOVERY**\n\nSTOP and reload.",
            created_date="2026-01-01",
            modified_date="2026-02-01T00:00:00+00:00",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="r-1",
            user_id="",
            record_type=RecordType.reasoning,
            title="**A RULE** 🎯 TAG 🎯",
            full_content="**Rule**: do it.\n**Final Conclusion**: Do it, because it broke once.",
            created_date="2026-01-02",
            modified_date="2026-03-04T00:00:00+00:00",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="r-2",
            user_id="",
            record_type=RecordType.reasoning,
            title="**OFF TEMPLATE**",
            full_content="**Rule**: no capsule here.",
            created_date="2026-01-03",
            modified_date="2026-03-05T00:00:00+00:00",
        )
    )
    async with Client(mcp) as client:
        out = (await client.call_tool("permanent_layer", {})).data

    assert "### **MEMORY RECOVERY**" in out["content"]  # the RAS half
    # the record id's first eight hex characters follow the title, so the rule is fetchable
    assert "### **A RULE** 🎯 TAG 🎯 (r1)\nDo it, because it broke once." in out["content"]
    assert out["content"].index("MEMORY RECOVERY") < out["content"].index("A RULE")
    assert "OFF TEMPLATE" not in out["content"]
    assert out["skipped"] == ["**OFF TEMPLATE**"]
    assert out["version"] == "2026-03-04"  # newest included modified_date, not typed
    assert len(out["hash"]) == 12  # a content hash, derived not typed
