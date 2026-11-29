"""awaken over both faces — HTTP /api/awaken + MCP awaken tool (SP-1 Step 3.2).

Both go through the same MemoryService.awaken() over a seeded temp DB."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from httpx import ASGITransport

from munnin.app import build_app
from munnin.configuration.config import Config
from munnin.data_entities.memory_record import MemoryRecord, RecordType, SharedRecord
from tests.conftest import AutoAgentRepository, auth_for, bearer, mcp_for, seed_login


def _mk(uuid: str, agent: str, rtype: RecordType, content: str, date: str) -> MemoryRecord:
    return MemoryRecord(
        uuid=uuid,
        user_id="",
        agent_id=agent,
        record_type=rtype,
        title=uuid,
        full_content=content,
        created_date=date,
    )


def _seed(db: Path) -> None:
    repo = AutoAgentRepository(db, user_id="alvi")
    repo.insert(_mk("id1", "meta", RecordType.identity, "I am meta", "2026-01-01"))
    repo.insert(_mk("r1", "meta", RecordType.reasoning, "agent reasoning", "2026-01-01"))
    repo.insert_shared(
        SharedRecord(
            uuid="sr1", user_id="", record_type=RecordType.reasoning,
            title="sr1", full_content="go slow", created_date="2026-01-01",
        )
    )
    repo.insert(_mk("ep1", "meta", RecordType.episode, "episode body", "2026-08-09"))
    repo.insert_shared(
        SharedRecord(
            uuid="up1", user_id="", record_type=RecordType.user_profile,
            title="User Profile", full_content="- **[USER-NAME]** = Alvi",
            created_date="2026-01-01",
        )
    )


async def test_http_awaken(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    _seed(db)
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    seed_login(db)
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=bearer()
    ) as client:
        resp = await client.get("/api/awaken", params={"agent_id": "meta"})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["agent_id"] == "meta"
    assert payload["identity"][0]["content"] == "I am meta"
    assert payload["shared"]["reasoning"][0]["uuid"] == "sr1"
    assert payload["latest_episode"]["uuid"] == "ep1"


async def test_http_awaken_invalid_domain_400(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    _seed(db)
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    seed_login(db)
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=bearer()
    ) as client:
        resp = await client.get("/api/awaken", params={"agent_id": "__shared__"})
    assert resp.status_code == 400


async def test_mcp_awaken_tool(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    _seed(db)
    mcp = mcp_for(db)
    async with Client(mcp) as client:
        tools = {t.name for t in await client.list_tools()}
        assert "awaken" in tools
        result = await client.call_tool("awaken", {"domain": "meta"})
    data = getattr(result, "data", None)
    assert data is not None
    assert data["agent_id"] == "meta"
    assert data["identity"][0]["content"] == "I am meta"


async def test_both_faces_carry_the_same_user_profile(tmp_path: Path) -> None:
    """Twin parity for the new payload key. The faces are thin adapters over one service,
    so this is really asserting that neither of them filters or reshapes layer i on the
    way out — which is the only way they could diverge."""
    db = tmp_path / "m.db"
    _seed(db)

    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    seed_login(db)
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=bearer()
    ) as client:
        http_payload = (await client.get("/api/awaken", params={"agent_id": "meta"})).json()

    async with Client(mcp_for(db)) as client:
        mcp_payload = (await client.call_tool("awaken", {"domain": "meta"})).data

    assert http_payload["shared"]["user_profile"] == mcp_payload["shared"]["user_profile"]
    assert http_payload["shared"]["user_profile"]["uuid"] == "up1"
    assert "[USER-NAME]" in http_payload["shared"]["user_profile"]["content"]


@pytest.mark.parametrize("mode", ["profile", "fresh", "full"])
async def test_awakening_modes_match_on_both_faces(tmp_path: Path, mode: str) -> None:
    db = tmp_path / "m.db"
    _seed(db)
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    seed_login(db)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
    ) as client:
        default = (await client.get("/api/awaken", params={"agent_id": "meta"})).json()
        response = await client.get("/api/awaken", params={"agent_id": "meta", "mode": mode})
    assert response.status_code == 200
    if mode != "full":
        del default["episodic_index"], default["latest_episode"]
    if mode == "profile":
        del default["reasoning"], default["shared"]["reasoning"]
    async with Client(mcp_for(db)) as client:
        result = await client.call_tool("awaken", {"domain": "meta", "mode": mode})
    assert response.json() == result.data == default
