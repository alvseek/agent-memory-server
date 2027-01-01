"""awaken's ``reasoning`` choice, over the service and both faces.

Two promises are pinned here. The default payload — no ``reasoning`` argument — is byte for
byte what it was before the choice existed: telegent's brain renders that payload into its
system prompt and would silently lose its agents' rules if it changed. And ``index`` swaps
the two reasoning lanes for ``{uuid, name, conclusion}`` rows, with no body anywhere under
them, identically on MCP and HTTP.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from httpx import ASGITransport

from munnin.app import build_app
from munnin.business_services.memory_service import MemoryService
from munnin.configuration.config import Config
from munnin.data_entities.memory_record import MemoryRecord, RecordType, SharedRecord
from tests.conftest import AutoAgentRepository, auth_for, bearer, mcp_for, seed_login

#: The default payload of every mode as both faces returned it on the commit before the
#: ``reasoning`` choice existed (``agent-memory-server`` 2f5aabb), over ``_seed`` below.
DEFAULT_SNAPSHOT = Path(__file__).with_name("awaken_default_snapshot.json")

SHARED_RULE = (
    "### SPEAK LEAN\n**Display Name**: Speak Lean\n**UUID**: sr-lean\n\n"
    "**Instruction**\nDefault to the shortest reply.\n\n"
    "**Final Conclusion**: Give the shortest complete answer."
)
OLDER_SHARED_RULE = (
    "### **DRY** ⭐ PATTERN ⭐\n**Rule**: Extract repeated logic.\n"
    "**Final Conclusion**: Extract logic repeated three times."
)
AGENT_RULE = (
    "### Deploy from main\n**Display Name**: Deploy Main\n**UUID**: different-in-body\n"
    "**Final Conclusion**: Deploy only artifacts built from verified main commits."
)
DRAFT_RULE = "### Draft\n**Instruction**\nNo capsule yet."


def _seed(db: Path) -> None:
    repo = AutoAgentRepository(db, user_id="alvi")
    repo.insert_shared(
        SharedRecord(
            uuid="sr-lean", user_id="", record_type=RecordType.reasoning,
            title="SPEAK LEAN", full_content=SHARED_RULE, created_date="2026-01-01",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="sr-dry", user_id="", record_type=RecordType.reasoning,
            title="**DRY** ⭐ PATTERN ⭐", full_content=OLDER_SHARED_RULE,
            created_date="2026-01-02",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="sras1", user_id="", record_type=RecordType.ras, title="sras1",
            full_content="**Trigger**: compacted", created_date="2026-01-01",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="sk1", user_id="", record_type=RecordType.knowledge, title="sk1",
            full_content="shared knowledge", content_summary="one line",
            created_date="2026-01-01",
        )
    )
    repo.insert_shared(
        SharedRecord(
            uuid="up1", user_id="", record_type=RecordType.user_profile,
            title="User Profile", full_content="- **[USER-NAME]** = Alvi",
            created_date="2026-01-01",
        )
    )
    for uuid, rtype, body, date in (
        ("id1", RecordType.identity, "I am meta", "2026-01-01"),
        ("em1", RecordType.emotional, "a moment", "2026-01-01"),
        ("kn1", RecordType.knowledge, "agent knowledge", "2026-01-01"),
        ("r-deploy", RecordType.reasoning, AGENT_RULE, "2026-01-01"),
        ("r-draft", RecordType.reasoning, DRAFT_RULE, "2026-01-02"),
        ("ep1", RecordType.episode, "### 2026-08-09 10.00 - one\nbody", "2026-08-09"),
    ):
        repo.insert(
            MemoryRecord(
                uuid=uuid, user_id="", agent_id="meta", record_type=rtype, title=uuid,
                full_content=body, created_date=date,
                content_summary="summary" if rtype in (
                    RecordType.knowledge, RecordType.episode
                ) else None,
            )
        )


async def _faces(db: Path, params: dict[str, str]) -> tuple[httpx.Response, dict]:
    """The same awakening asked of both faces: the HTTP response and the MCP tool's data."""
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    seed_login(db)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
    ) as client:
        response = await client.get("/api/awaken", params={"agent_id": "meta", **params})
    arguments = {"domain": "meta", **params}
    async with Client(mcp_for(db)) as client:
        result = await client.call_tool("awaken", arguments)
    return response, result.data


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "m.db"
    _seed(path)
    return path


# --- the default is unchanged ---


@pytest.mark.parametrize("mode", ["full", "fresh", "profile"])
async def test_default_payload_is_the_recorded_snapshot(db: Path, mode: str) -> None:
    snapshot = json.loads(DEFAULT_SNAPSHOT.read_text(encoding="utf-8"))[mode]
    params = {} if mode == "full" else {"mode": mode}
    response, mcp_data = await _faces(db, params)
    assert response.status_code == 200
    assert response.json() == snapshot
    assert mcp_data == snapshot


async def test_explicit_bodies_is_the_default(db: Path) -> None:
    default, default_mcp = await _faces(db, {})
    bodies, bodies_mcp = await _faces(db, {"reasoning": "bodies"})
    assert bodies.json() == default.json() == bodies_mcp == default_mcp


# --- index form ---


def _service(db: Path) -> MemoryService:
    return MemoryService(AutoAgentRepository(db, user_id="alvi"), user_id="alvi")


@pytest.mark.parametrize("mode", ["fresh", "full"])
def test_index_replaces_both_reasoning_lanes(db: Path, mode: str) -> None:
    payload = _service(db).awaken("meta", mode=mode, reasoning="index")

    assert "reasoning" not in payload
    assert "reasoning" not in payload["shared"]
    assert payload["shared"]["reasoning_index"] == [
        {"uuid": "sr-lean", "name": "Speak Lean",
         "conclusion": "Give the shortest complete answer."},
        {"uuid": "sr-dry", "name": "**DRY** ⭐ PATTERN ⭐",
         "conclusion": "Extract logic repeated three times."},
    ]
    assert payload["reasoning_index"] == [
        {"uuid": "r-deploy", "name": "Deploy Main",
         "conclusion": "Deploy only artifacts built from verified main commits."},
        {"uuid": "r-draft", "name": "r-draft", "conclusion": None},
    ]
    for row in payload["shared"]["reasoning_index"] + payload["reasoning_index"]:
        assert set(row) == {"uuid", "name", "conclusion"}


def test_index_leaves_every_other_layer_as_the_default_has_it(db: Path) -> None:
    service = _service(db)
    default = service.awaken("meta")
    index = service.awaken("meta", reasoning="index")
    for payload in (default, index):
        payload.pop("reasoning", None)
        payload.pop("reasoning_index", None)
        payload["shared"].pop("reasoning", None)
        payload["shared"].pop("reasoning_index", None)
        payload["shared"].pop("anchor_hash", None)
    assert index == default


@pytest.mark.parametrize("mode", ["fresh", "full"])
def test_index_carries_the_hash_of_the_always_on_block(db: Path, mode: str) -> None:
    service = _service(db)
    before = service.permanent_layer()["hash"]
    assert service.awaken("meta", mode=mode, reasoning="index")["shared"]["anchor_hash"] == before

    repo = AutoAgentRepository(db, user_id="alvi")
    repo.insert_shared(
        SharedRecord(
            uuid="sr-new", user_id="", record_type=RecordType.reasoning, title="NEW",
            full_content="**Final Conclusion**: A new rule.", created_date="2026-01-03",
        )
    )
    after = service.awaken("meta", mode=mode, reasoning="index")["shared"]["anchor_hash"]
    assert after == service.permanent_layer()["hash"] != before


@pytest.mark.parametrize("mode", ["full", "fresh", "profile"])
def test_readers_of_whole_rules_never_get_the_hash(db: Path, mode: str) -> None:
    """Such a reader turns every field into its agent's prompt."""
    assert "anchor_hash" not in _service(db).awaken("meta", mode=mode)["shared"]


def test_index_changes_nothing_in_profile_mode(db: Path) -> None:
    service = _service(db)
    assert service.awaken("meta", mode="profile", reasoning="index") == service.awaken(
        "meta", mode="profile"
    )


def test_an_unknown_reasoning_form_is_refused(db: Path) -> None:
    with pytest.raises(ValueError, match="unknown reasoning form"):
        _service(db).awaken("meta", reasoning="summaries")  # type: ignore[arg-type]


async def test_http_refuses_an_unknown_reasoning_form(db: Path) -> None:
    response, _ = await _faces(db, {})
    assert response.status_code == 200
    app = build_app(Config(db_path=db, user_id="alvi"), auth=auth_for("alvi"))
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
    ) as client:
        refused = await client.get(
            "/api/awaken", params={"agent_id": "meta", "reasoning": "summaries"}
        )
    assert refused.status_code == 422


@pytest.mark.parametrize("mode", ["fresh", "full"])
async def test_both_faces_return_the_same_index(db: Path, mode: str) -> None:
    response, mcp_data = await _faces(db, {"mode": mode, "reasoning": "index"})
    assert response.status_code == 200
    assert response.json() == mcp_data
    assert "reasoning_index" in mcp_data and "reasoning" not in mcp_data


async def test_the_mcp_tool_declares_the_choice(db: Path) -> None:
    async with Client(mcp_for(db)) as client:
        tool = next(t for t in await client.list_tools() if t.name == "awaken")
    schema = tool.inputSchema["properties"]["reasoning"]
    assert schema["default"] == "bodies"
    assert set(schema["enum"]) == {"bodies", "index"}
    assert "get_memory" in schema["description"]
