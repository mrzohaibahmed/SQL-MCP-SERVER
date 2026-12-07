"""Tests for HTTP mode: bearer-token auth, /health, startup checks, token generator.

A real uvicorn server is started on a free local port (SQLite sample database) and
exercised with raw HTTP requests and with the MCP client.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import anyio
import httpx2
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import create_sample_db  # noqa: E402
import generate_token  # noqa: E402
import server as server_module  # noqa: E402
from mcp import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from server import (  # noqa: E402
    MIN_TOKEN_LENGTH,
    BearerAuthMiddleware,
    ConfigError,
    Settings,
    build_http_app,
    check_auth_token,
    create_server,
    http_server_config,
    main,
)
from test_server import EXPECTED_TOOLS  # noqa: E402

TOKEN = generate_token.generate_token()
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "test", "version": "1"}},
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    tmp = tmp_path_factory.mktemp("http")
    db = create_sample_db.build(tmp / "sample.db")
    port = _free_port()
    settings = Settings(
        database_url=f"sqlite:///{db.as_posix()}",
        query_log_path=tmp / "queries.log",
        host="127.0.0.1",
        port=port,
        auth_token=TOKEN,
    )
    app = build_http_app(create_server(settings), settings)
    server = uvicorn.Server(http_server_config(app, settings))  # production settings
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def request(base_url: str, method: str, path: str, body: dict | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    """Send one raw HTTP request (no MCP client involved)."""
    host_port = base_url.removeprefix("http://")
    conn = http.client.HTTPConnection(host_port, timeout=10)
    all_headers = {"Accept": "application/json, text/event-stream"}
    if body is not None:
        all_headers["Content-Type"] = "application/json"
    all_headers.update(headers or {})
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers=all_headers)
    resp = conn.getresponse()
    data = resp.read()
    result = resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    conn.close()
    return result


async def _list_tools_and_query(url: str, token: str) -> tuple[set[str], Any]:
    http_client = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                     timeout=30)
    async with http_client:
        async with Client(streamable_http_client(url, http_client=http_client)) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            result = await client.call_tool("run_query",
                                            {"sql": "SELECT COUNT(*) AS n FROM orders"})
            return tools, result


# ------------------------------------------------------------------------------------
# Authentication
# ------------------------------------------------------------------------------------


def test_missing_token_is_401(base_url: str) -> None:
    status, headers, body = request(base_url, "POST", "/mcp", INITIALIZE)
    assert status == 401
    assert headers["www-authenticate"].startswith("Bearer")
    assert json.loads(body)["error"] == "unauthorized"


@pytest.mark.parametrize("value", [
    "Bearer wrong-token",
    "Bearer " + "x" * len(TOKEN),          # same length, wrong
    "Bearer " + TOKEN[:-1],                # one character short
    "Bearer " + TOKEN + "x",               # one character extra
    "Bearer ",                             # empty token
    "Bearer",                              # no token at all
    TOKEN,                                 # no scheme
    "Basic " + TOKEN,                      # wrong scheme
    "Token " + TOKEN,
])
def test_wrong_token_is_401(base_url: str, value: str) -> None:
    status, _, _ = request(base_url, "POST", "/mcp", INITIALIZE,
                           headers={"Authorization": value})
    assert status == 401


def test_every_path_and_method_needs_the_token(base_url: str) -> None:
    for method, path in (("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/"),
                         ("GET", "/does-not-exist"), ("POST", "/health"),
                         ("GET", "/.well-known/oauth-protected-resource")):
        status, _, _ = request(base_url, method, path)
        assert status == 401, (method, path)


def test_correct_token_lists_tools_and_runs_queries(base_url: str) -> None:
    tools, result = anyio.run(_list_tools_and_query, f"{base_url}/mcp", TOKEN)
    assert tools == EXPECTED_TOOLS
    assert not result.is_error
    assert result.structured_content["rows"] == [[320]]


def test_bearer_scheme_is_case_insensitive(base_url: str) -> None:
    status, _, body = request(base_url, "POST", "/mcp", INITIALIZE,
                              headers={"Authorization": f"bearer {TOKEN}"})
    assert status == 200, body
    assert b"serverInfo" in body


def test_works_behind_a_proxy_or_tunnel(base_url: str) -> None:
    """A proxy/tunnel forwards the public Host name (and a browser-style Origin may be
    present); with HOST=127.0.0.1 the request must still be served, not answered 421/403."""
    for extra in ({"Host": "abc-def.trycloudflare.com"},
                  {"Host": "mcp.example.com", "Origin": "https://claude.ai"}):
        status, _, body = request(base_url, "POST", "/mcp", INITIALIZE,
                                  headers={"Authorization": f"Bearer {TOKEN}", **extra})
        assert status == 200, (extra, status, body)
        assert b"serverInfo" in body
        status, _, _ = request(base_url, "POST", "/mcp", INITIALIZE, headers=extra)
        assert status == 401  # and still nothing without the token


def test_wrong_token_client_gets_no_tools(base_url: str) -> None:
    with pytest.raises(BaseException):
        anyio.run(_list_tools_and_query, f"{base_url}/mcp", "x" * 64)


def test_rejections_are_logged_without_the_token(base_url: str,
                                                 caplog: pytest.LogCaptureFixture) -> None:
    secret_guess = "Bearer guess-" + "s" * 40
    with caplog.at_level(logging.WARNING, logger="sql_mcp.auth"):
        request(base_url, "POST", "/mcp", INITIALIZE,
                headers={"Authorization": secret_guess, "X-Forwarded-For": "203.0.113.7"})
        request(base_url, "POST", "/mcp", INITIALIZE,
                headers={"Authorization": "Bearer " + TOKEN[:-2]})
        deadline = time.monotonic() + 5
        while len(caplog.records) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
    messages = [r.getMessage() for r in caplog.records if r.name == "sql_mcp.auth"]
    assert len(messages) >= 2
    first, second = messages[0], messages[1]
    # X-Forwarded-For is trusted from 127.0.0.1 (a local reverse proxy), so the logged
    # IP is the original client; the raw header is logged too.
    assert "ip=203.0.113.7" in first
    assert "x_forwarded_for='203.0.113.7'" in first
    assert "ip=127.0.0.1" in second and "x_forwarded_for" not in second
    assert re.search(r"time=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", first)
    assert "reason=invalid token" in first
    joined = "\n".join(messages)
    assert "guess-" not in joined and TOKEN[:-2] not in joined and TOKEN not in joined


@pytest.mark.parametrize("value, hint", [
    (f"Bearer Bearer {TOKEN}", "'Bearer' appears twice"),
    (f'Bearer "{TOKEN}"', "wrapped in quotes"),
    (f"Bearer {TOKEN[:30]} {TOKEN[30:]}", "contains a space"),
    (f"Bearer {TOKEN[:-1]}", f"presented token is {len(TOKEN) - 1} characters"),
])
def test_invalid_token_log_explains_common_mistakes(value: str, hint: str) -> None:
    middleware = BearerAuthMiddleware(lambda *a: None, TOKEN)
    scope = {"type": "http", "headers": [(b"authorization", value.encode())]}
    reason = middleware._check(scope)
    assert reason is not None and reason.startswith("invalid token") and hint in reason
    assert TOKEN not in reason and TOKEN[:20] not in reason and TOKEN[-20:] not in reason


def test_tokens_are_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = server_module.hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(server_module.hmac, "compare_digest", spy)
    middleware = BearerAuthMiddleware(app=None, token=TOKEN)
    assert middleware.token_ok(TOKEN) is True
    assert middleware.token_ok("short") is False
    assert middleware.token_ok("") is False
    assert middleware.token_ok(None) is False
    assert len(calls) == 4
    # digests of equal length are compared, so the token length doesn't leak either
    assert all(len(a) == len(b) == 32 for a, b in calls)


# ------------------------------------------------------------------------------------
# /health
# ------------------------------------------------------------------------------------


def test_health_needs_no_token_and_reveals_nothing(base_url: str) -> None:
    status, headers, body = request(base_url, "GET", "/health")
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert json.loads(body) == {"status": "ok"}
    assert "server" not in headers  # no uvicorn version banner


def test_health_also_works_with_a_token(base_url: str) -> None:
    status, _, body = request(base_url, "GET", "/health",
                              headers={"Authorization": f"Bearer {TOKEN}"})
    assert status == 200 and json.loads(body) == {"status": "ok"}


def test_health_does_not_touch_the_database(tmp_path: Path) -> None:
    """A broken DATABASE_URL must not affect /health (it reports the process only)."""
    settings = Settings(database_url="mysql+pymysql://u:p@127.0.0.1:1/none",
                        auth_token=TOKEN, host="127.0.0.1",
                        query_log_path=tmp_path / "q.log")
    app = build_http_app(create_server(settings), settings)
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/health", "headers": [],
             "client": ("127.0.0.1", 1)}
    anyio.run(app, scope, receive, send)
    assert sent[0]["status"] == 200
    assert json.loads(sent[1]["body"]) == {"status": "ok"}


# ------------------------------------------------------------------------------------
# Startup checks and configuration
# ------------------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, "", "x" * (MIN_TOKEN_LENGTH - 1)])
def test_http_mode_refuses_to_start_without_a_strong_token(
        token: str | None, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///sample_sales.db")
    if token is None:
        monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    monkeypatch.setattr(server_module, "run_http",
                        lambda *a, **k: pytest.fail("server must not start"))
    monkeypatch.setattr(server_module, "configure_logging", lambda: None)
    # Ignore the developer's real .env (it may hold a valid token).
    monkeypatch.setattr(server_module, "load_dotenv", lambda *a, **k: False)
    with caplog.at_level(logging.ERROR, logger="sql_mcp"):
        assert main(["--http"]) == 2
    text = caplog.text
    assert "MCP_AUTH_TOKEN" in text
    if token:
        assert token not in text


def test_http_mode_starts_with_a_strong_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///sample_sales.db")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "y" * MIN_TOKEN_LENGTH)
    started: list[Settings] = []
    monkeypatch.setattr(server_module, "run_http", lambda srv, s: started.append(s))
    monkeypatch.setattr(server_module, "configure_logging", lambda: None)
    assert main(["--http"]) == 0
    assert started and started[0].auth_token == "y" * MIN_TOKEN_LENGTH


def test_stdio_mode_does_not_need_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite:///sample_sales.db")
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    ran: list[bool] = []
    monkeypatch.setattr(server_module.MCPServer, "run", lambda self, *a, **k: ran.append(True))
    monkeypatch.setattr(server_module, "configure_logging", lambda: None)
    assert main([]) == 0 and ran


def test_check_auth_token() -> None:
    for bad in (None, "", "a" * 31):
        with pytest.raises(ConfigError):
            check_auth_token(bad)
    assert check_auth_token("a" * 32) == "a" * 32


def test_host_port_and_token_from_env() -> None:
    settings = Settings.from_env({"DATABASE_URL": "sqlite:///x.db"})
    assert settings.host == "127.0.0.1" and settings.port == 8000
    assert settings.auth_token is None
    settings = Settings.from_env({"DATABASE_URL": "sqlite:///x.db", "HOST": "127.0.0.1",
                                  "PORT": "10000", "MCP_AUTH_TOKEN": f"  {TOKEN}  "})
    assert (settings.host, settings.port, settings.auth_token) == ("127.0.0.1", 10000, TOKEN)
    assert TOKEN not in repr(settings)


# ------------------------------------------------------------------------------------
# Token generator
# ------------------------------------------------------------------------------------


def test_generate_token_script() -> None:
    out = [subprocess.run([sys.executable, str(ROOT / "generate_token.py")],
                          capture_output=True, text=True, check=True).stdout.strip()
           for _ in range(2)]
    for token in out:
        assert len(token) >= 64
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
        check_auth_token(token)
    assert out[0] != out[1]
    env_line = subprocess.run([sys.executable, str(ROOT / "generate_token.py"), "--env"],
                              capture_output=True, text=True, check=True).stdout.strip()
    assert env_line.startswith("MCP_AUTH_TOKEN=") and len(env_line) > 70
