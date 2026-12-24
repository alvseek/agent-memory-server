"""An insert may name its own record ID. Both faces accept one only within the same account."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastmcp.exceptions import ToolError
from httpx import ASGITransport

from munnin.app import build_app
from munnin.configuration.config import Config
from tests.conftest import (
    auth_for,
    bearer,
    mcp_client_for,
    running,
    seed_agent,
    seed_login,
    token_for,
)

CF = Path(__file__).resolve().parents[2] / "control-files"
ID = "aaaaaaaa-0000-4000-8000-000000000001"


@pytest.mark.parametrize("scope", ["agent", "shared"])
async def test_an_id_is_accepted_only_within_its_own_account(tmp_path: Path, scope: str) -> None:
    db = tmp_path / "m.db"
    app = build_app(
        Config(db_path=db, content_root=CF, user_id="alvi"), auth=auth_for("alvi", "roy")
    )
    for user in ("alvi", "roy"):
        seed_login(db, user)
        seed_agent(db, "meta", user_id=user)

    def body(content: str) -> dict[str, str]:
        # Types that need neither a template version nor a summary.
        kind = (
            {"agent_id": "meta", "record_type": "identity"}
            if scope == "agent"
            else {"scope": "shared", "record_type": "ras"}
        )
        return {"uuid": ID, "title": "t", "content": content, **kind}

    async with running(app), httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        async def insert(user: str, content: str) -> httpx.Response:
            return await http.post("/api/insert", json=body(content), headers=bearer(user))

        async def stored() -> str:
            read = await http.get(f"/api/record/{ID}", headers=bearer("alvi"))
            return read.json()["content"]

        assert (await insert("alvi", "first")).status_code == 200
        assert (await insert("alvi", "second")).status_code == 200
        assert await stored() == "second"

        refused = await insert("roy", "other")
        assert refused.status_code == 400
        assert "not available" in refused.text and "alvi" not in refused.text
        async with mcp_client_for(app, token_for("roy")) as mcp:
            with pytest.raises(ToolError, match="not available"):
                await mcp.call_tool("insert_memory", body("other"))
        assert await stored() == "second"
