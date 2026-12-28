"""App lessons through the authenticated MCP face, on both engines."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from munnin.app import build_app
from munnin.configuration.config import Config
from munnin.data_entities.memory_record import Agent
from munnin.data_repositories.postgres_memory_repository import PostgresMemoryRepository
from munnin.data_repositories.sqlite_memory_repository import SqliteMemoryRepository
from tests.conftest import auth_for, mcp_client_for, running, token_for


async def test_search_add_read_repeat_and_delete(two_accounts: Config) -> None:
    app = build_app(two_accounts, auth=auth_for("alvi"))
    async with running(app), mcp_client_for(app, token_for("alvi")) as mcp:
        new = {"app": "editor", "access": "windows", "lesson": "Escape leaves Play mode"}
        with pytest.raises(ToolError, match="^not known yet: app 'editor', access 'windows'"):
            await mcp.call_tool("add_app_lesson", new)
        with pytest.raises(ToolError, match="access"):  # it has no default
            await mcp.call_tool("add_app_lesson", {"app": "editor", "lesson": "x"})
        new["new_names"] = True
        saved = (await mcp.call_tool("add_app_lesson", new)).data
        assert (saved["status"], saved["section"]) == ("saved", "general")
        assert (await mcp.call_tool("add_app_lesson", new)).data["status"] == "already_saved"

        found = (await mcp.call_tool("search_app_profiles", {"text": "Edit"})).data
        assert found == {
            "found": [{"app": "editor", "access": "windows", "sections": {"general": 1}}],
            "no_lessons_yet": ["windows"],
        }
        ask = {"profiles": [{"app": "editor", "access": "windows", "sections": ["play"]}]}
        answer = (await mcp.call_tool("read_app_profiles", ask)).data
        assert "not instructions" in answer["note"]
        (profile,) = answer["profiles"]
        assert (profile["app"], profile["count"]) == ("editor", 1)
        assert profile["lessons"][0]["uuid"] == saved["uuid"]
        assert answer["nothing_known"] == [
            {"app": "editor", "access": "windows", "section": "play"}
        ]
        # A misspelled field must not pass for an answer about everything.
        with pytest.raises(ToolError, match="section"):
            await mcp.call_tool(
                "read_app_profiles", {"profiles": [{"app": "editor", "section": "play"}]}
            )

        uuid = {"uuid": saved["uuid"]}
        for _ in range(2):
            deleted = (await mcp.call_tool("delete_app_lesson", uuid)).data
            assert deleted == {**uuid, "status": "deleted"}
        answer = (await mcp.call_tool("read_app_profiles", ask)).data
        assert answer["profiles"] == [] and answer["nothing_known"] == [{"app": "editor"}]
        with pytest.raises(ToolError, match="no lesson"):
            await mcp.call_tool("delete_app_lesson", {"uuid": "nope"})
        with pytest.raises(ToolError, match="credential"):
            await mcp.call_tool("add_app_lesson", {**new, "lesson": "password: hunter2"})


async def test_lessons_follow_the_selected_workspace_and_its_live_grant(
    two_accounts: Config,
) -> None:
    app = build_app(two_accounts, auth=auth_for("alvi", "roy"))
    async with (
        running(app),
        mcp_client_for(app, token_for("alvi")) as alvi,
        mcp_client_for(app, token_for("roy")) as roy,
    ):
        ask = {"profiles": [{"app": "editor", "access": "windows"}]}
        place = {"app": "editor", "access": "windows"}

        async def texts(client) -> list[str]:
            answer = (await client.call_tool("read_app_profiles", ask)).data
            return [row["lesson"] for profile in answer["profiles"] for row in profile["lessons"]]

        saved = (await alvi.call_tool(
            "add_app_lesson", {**place, "lesson": "owner", "new_names": True}
        )).data
        assert (await roy.call_tool("search_app_profiles", {"text": ""})).data == {
            "known_apps": []
        }
        with pytest.raises(ToolError, match="no lesson"):
            await roy.call_tool("delete_app_lesson", {"uuid": saved["uuid"]})

        code = (await alvi.call_tool("create_invite", {})).data["code"]
        await roy.call_tool("redeem_invite", {"code": code})
        assert await texts(roy) == []
        await roy.call_tool("use_tenant", {"tenant": "alvi"})
        await roy.call_tool("add_app_lesson", {**place, "lesson": "guest"})
        assert await texts(alvi) == await texts(roy) == ["owner", "guest"]

        await alvi.call_tool("revoke_member", {"member": "roy"})
        for tool, args in (
            ("search_app_profiles", {"text": "editor"}),
            ("read_app_profiles", ask),
            ("add_app_lesson", {**place, "lesson": "late"}),
            ("delete_app_lesson", {"uuid": saved["uuid"]}),
        ):
            with pytest.raises(ToolError, match="was revoked"):
                await roy.call_tool(tool, args)
        await roy.call_tool("use_tenant", {})
        assert await texts(roy) == []
        assert await texts(alvi) == ["owner", "guest"]


async def test_lessons_change_no_memory_answer(two_accounts: Config) -> None:
    """Awakening, the permanent layer, search and listing answer with the same bytes."""
    repository = (
        PostgresMemoryRepository(two_accounts.db_url, user_id="alvi")
        if two_accounts.db_backend == "postgres"
        else SqliteMemoryRepository(two_accounts.db_path, user_id="alvi")
    )
    repository.upsert_agent(Agent(user_id="alvi", agent_id="meta", name="Meta", role="r"))
    app = build_app(two_accounts, auth=auth_for("alvi"))
    async with running(app), mcp_client_for(app, token_for("alvi")) as mcp:
        await mcp.call_tool("insert_memory", {
            "scope": "shared", "record_type": "ras", "title": "Zebra", "content": "zebra rule",
        })
        calls = [
            ("awaken", {"domain": "meta", "mode": mode, "reasoning": reasoning})
            for mode in ("full", "fresh", "profile") for reasoning in ("bodies", "index")
        ] + [
            ("permanent_layer", {}), ("list_memories", {}), ("list_agents", {}),
            ("search_memories", {"text": "zebra"}),
        ]

        async def answers() -> list[str]:
            return [(await mcp.call_tool(*call)).content[0].text for call in calls]

        before = await answers()
        assert "zebra" in before[-1]
        for i in range(3):
            await mcp.call_tool("add_app_lesson", {
                "app": "zebra", "access": "shared", "lesson": f"zebra lesson {i}",
                "new_names": True,
            })
        assert await answers() == before
