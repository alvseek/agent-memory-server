"""What a caller passes never reaches the log, proved on everything a real server writes.

The server runs as its own process, because the log is what comes out of that process: Munnin's
lines, FastMCP's, the MCP SDK's, uvicorn's, and whatever Python prints by itself.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

SECRET = "hunter2xLEAKME"
PASSWORD = f"password: {SECRET}"

#: The server with every logger at its most talkative.
_DEBUG = """
import logging, uvicorn
logging.basicConfig(level=logging.DEBUG)
run = uvicorn.run
uvicorn.run = lambda app, **options: run(app, log_level="trace", **options)
from munnin.__main__ import main
main()
"""


class _Server:
    def __init__(self, url: str, log: Path) -> None:
        self.url = url
        self._log = log

    def log(self) -> str:
        """All output so far. Rich may break a line anywhere, so the spaces are evened out."""
        return re.sub(r"\s+", " ", self._log.read_text(encoding="utf-8", errors="replace"))


@pytest.fixture(params=["usual", "debug"])
def server(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Server]:
    yield from _start(request.param, tmp_path, {})


@pytest.fixture(params=["usual", "debug"])
def pg_server(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Server]:
    """The same server on PostgreSQL, the only store that runs a pattern."""
    url = os.getenv("MUNNIN_PG_TEST_URL")
    if not url:
        pytest.skip("MUNNIN_PG_TEST_URL not set")
    import psycopg

    with psycopg.connect(url) as conn:
        assert conn.info.dbname.startswith("pagination_qa_"), "not a disposable test database"
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    yield from _start(
        request.param, tmp_path, {"MUNNIN_DB_BACKEND": "postgres", "MUNNIN_DB_URL": url}
    )


def _start(level: str, tmp_path: Path, store: dict[str, str]) -> Iterator[_Server]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {name: value for name, value in os.environ.items() if not name.startswith("MUNNIN_")}
    env |= {
        "MUNNIN_AUTH": "off", "MUNNIN_PORT": str(port), "MUNNIN_PUBLIC_BASE_URL": url,
        "MUNNIN_DB_PATH": str(tmp_path / "m.db"), "MUNNIN_CONTENT_ROOT": str(tmp_path / "none"),
        "COLUMNS": "2000", "PYTHONIOENCODING": "utf-8", **store,
    }
    command = [sys.executable, "-m", "munnin"]
    if level == "debug":
        env["FASTMCP_LOG_LEVEL"] = "DEBUG"
        command = [sys.executable, "-c", _DEBUG]
    log = tmp_path / "server.log"
    with log.open("wb") as output:
        process = subprocess.Popen(command, stdout=output, stderr=output, env=env)
        try:
            for _ in range(300):
                try:
                    httpx.get(f"{url}/health", timeout=1)
                    break
                except httpx.TransportError:
                    assert process.poll() is None, log.read_text(encoding="utf-8")
                    time.sleep(0.1)
            else:
                pytest.fail("the server did not start")
            yield _Server(url, log)
        finally:
            process.terminate()
            process.wait(timeout=20)


async def test_no_argument_of_a_tool_call_reaches_the_log(server: _Server) -> None:
    lesson = {"app": "editor", "access": "windows", "lesson": PASSWORD, "new_names": True}
    record = {"scope": "shared", "record_type": "ras", "content": PASSWORD}
    failing = [
        # A missing field, a wrong type, and a call Munnin itself refuses.
        ("add_app_lesson", {"app": "editor", "lesson": PASSWORD}),
        ("add_app_lesson", {**lesson, "lesson": {"text": PASSWORD}}),
        ("add_app_lesson", lesson),
        ("insert_memory", {"scope": "shared", "content": PASSWORD}),
        ("insert_memory", {**record, "content": [PASSWORD]}),
        ("insert_memory", {**record, "scope": PASSWORD}),
        # The refusals whose message repeats a value, and a value inside a list of models.
        ("get_memory", {"uuid": PASSWORD}),
        ("read_app_profiles", {"profiles": [{"app": "editor", "access": [PASSWORD]}]}),
        # The searches this store refuses: a pattern, and a filter.
        ("grep_memories", {"pattern": PASSWORD}),
        ("search_memories", {"text": SECRET, "tag": PASSWORD}),
    ]
    async with Client(f"{server.url}/mcp") as mcp:
        answers = []
        for tool, arguments in failing:
            with pytest.raises(ToolError) as refusal:
                await mcp.call_tool(tool, arguments)
            answers.append(str(refusal.value))
        # Accepted calls count too: at debug level the libraries write down calls and answers.
        await mcp.call_tool("insert_memory", record)
        await mcp.call_tool("search_memories", {"text": SECRET})

    log = server.log()
    assert SECRET not in log
    # The log still says which tool, which field and what kind of error.
    assert "tool 'add_app_lesson' failed: ValidationError (access: missing_argument)" in log
    assert "tool 'add_app_lesson' failed: ValidationError (lesson: string_type)" in log
    assert "tool 'add_app_lesson' failed: ToolError from LessonRefused" in log
    assert "tool 'insert_memory' failed: ValidationError (record_type: missing_argument)" in log
    assert "tool 'insert_memory' failed: ValidationError (content: string_type)" in log
    assert "tool 'insert_memory' failed: ToolError from ValueError" in log
    assert "failed: ValidationError (profiles.0.access: string_type)" in log
    assert "tool 'grep_memories' failed: ToolError from NeedsPostgres" in log
    assert "tool 'search_memories' failed: ToolError from NeedsPostgres" in log
    assert "memory_service.py" in log  # where the unplanned refusal came from
    # The caller still reads what is wrong.
    assert "access" in answers[0] and "Missing required argument" in answers[0]
    assert "credential" in answers[2]
    assert "invalid scope" in answers[5]


async def test_a_call_that_is_no_call_at_all_stays_out_too(server: _Server) -> None:
    """The SDK refuses arguments that are not an object before FastMCP sees a tool call."""
    headers = {"Accept": "application/json, text/event-stream"}
    hello = {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    }
    async with httpx.AsyncClient(base_url=server.url, headers=headers, timeout=10) as http:

        async def send(method: str, params: dict, **ident: int) -> httpx.Response:
            return await http.post(
                "/mcp", json={"jsonrpc": "2.0", "method": method, "params": params, **ident}
            )

        first = await send("initialize", hello, id=1)
        http.headers["mcp-session-id"] = first.headers["mcp-session-id"]
        await send("notifications/initialized", {})
        call = {"name": "insert_memory", "arguments": PASSWORD}
        assert "error" in (await send("tools/call", call, id=2)).text
        await send("notifications/progress", {"progressToken": [PASSWORD]})
        await http.post("/mcp", content=f'{{"broken": "{PASSWORD}"',
                        headers={"Content-Type": "application/json"})
    log = server.log()
    assert SECRET not in log
    assert " CallToolRequest.params.arguments: dict_type" in log


async def test_no_http_value_reaches_the_log(server: _Server) -> None:
    async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
        body = {"scope": "shared", "record_type": "ras", "content": PASSWORD}
        assert (await http.post("/api/insert", json={"content": PASSWORD})).status_code == 422
        assert (await http.post("/api/insert", json={**body, "content": [PASSWORD]})
                ).status_code == 422
        assert (await http.post("/api/insert", json={**body, "scope": PASSWORD})
                ).status_code == 400
        assert (await http.post("/api/insert", json=body)).status_code == 200
        assert (await http.get("/api/search", params={"text": SECRET})).status_code == 200
        assert (await http.get("/api/query", params={"project": SECRET})).status_code == 200
        assert (await http.get("/api/grep", params={"pattern": SECRET})).status_code == 400
        assert (await http.get("/api/search", params={"text": SECRET, "tag": SECRET})
                ).status_code == 400
    log = server.log()
    assert SECRET not in log
    assert '"GET /api/search?... HTTP/1.1" 200' in log
    assert '"GET /api/grep?... HTTP/1.1" 400' in log
    assert '"POST /api/insert HTTP/1.1" 422' in log


#: Takes PostgreSQL far past the time limit on the record below, and carries the secret.
SLOW = rf"(.*)(.*)(.*)\3\2\1$|{SECRET}"


@pytest.mark.postgres
async def test_no_pattern_reaches_the_log_also_when_invalid_or_stopped(pg_server: _Server) -> None:
    slow = {"scope": "shared", "record_type": "ras", "content": "ab" * 500 + "c"}
    async with Client(f"{pg_server.url}/mcp") as mcp:
        await mcp.call_tool("insert_memory", slow)
        answers = {}
        for name, tool, arguments in (
            ("invalid", "grep_memories", {"pattern": f"({SECRET}"}),
            ("stopped", "grep_memories", {"pattern": SLOW}),
            ("too long", "grep_memories", {"pattern": SECRET * 40}),
            ("long text", "search_memories", {"text": SECRET * 80}),
        ):
            with pytest.raises(ToolError) as refusal:
                await mcp.call_tool(tool, arguments)
            answers[name] = str(refusal.value)
        # Accepted searches count too, filters included.
        await mcp.call_tool("grep_memories", {"pattern": SECRET, "tag": SECRET})
        await mcp.call_tool("search_memories", {"text": SECRET, "project": SECRET})
    async with httpx.AsyncClient(base_url=pg_server.url, timeout=20) as http:
        for route, params, status in (
            ("/api/grep", {"pattern": f"({SECRET}"}, 400),
            ("/api/grep", {"pattern": SLOW}, 400),
            ("/api/grep", {"pattern": SECRET, "agent_id": SECRET}, 200),
            ("/api/search", {"text": SECRET, "tag": SECRET}, 200),
        ):
            assert (await http.get(route, params=params)).status_code == status, (route, params)

    log = pg_server.log()
    assert SECRET not in log
    assert "tool 'grep_memories' failed: ToolError from InvalidPattern" in log
    assert "tool 'grep_memories' failed: ToolError from PatternTimeout" in log
    assert "tool 'search_memories' failed: ToolError from ValueError" in log
    assert '"GET /api/grep?... HTTP/1.1" 400' in log
    # The caller still reads what is wrong, without the pattern.
    assert "parentheses" in answers["invalid"]
    assert "longer than 3 seconds" in answers["stopped"]
    assert "500" in answers["too long"] and "1000" in answers["long text"]
    assert all(SECRET not in answer for answer in answers.values())
