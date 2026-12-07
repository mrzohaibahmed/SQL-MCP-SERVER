"""Tests for WSGI mode (cPanel / Phusion Passenger, via passenger_wsgi.py).

The WSGI app from create_wsgi_app() is served by the standard library's WSGI server in a
thread (Passenger is a WSGI server too) and exercised with raw HTTP and the MCP client.
"""

from __future__ import annotations

import json
import os
import socketserver
import sys
import threading
from pathlib import Path
from typing import Any, Iterator
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import create_sample_db  # noqa: E402
import generate_token  # noqa: E402
from server import create_wsgi_app  # noqa: E402
from test_http_auth import INITIALIZE, _list_tools_and_query, request  # noqa: E402
from test_server import EXPECTED_TOOLS, ok  # noqa: E402

TOKEN = generate_token.generate_token()
ENV_KEYS = ("DATABASE_URL", "MCP_AUTH_TOKEN", "QUERY_LOG_PATH", "SERVER_NAME")


class _ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass


def _serve(app: Any) -> tuple[str, Any]:
    httpd = make_server("127.0.0.1", 0, app, server_class=_ThreadingWSGIServer,
                        handler_class=_QuietHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{httpd.server_port}", httpd


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No settings from the real environment; an empty .env file to load instead."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    return env_file


@pytest.fixture
def wsgi_url(clean_env: Path, tmp_path: Path) -> Iterator[str]:
    db = create_sample_db.build(tmp_path / "sample.db")
    clean_env.write_text(
        f"DATABASE_URL=sqlite:///{db.as_posix()}\n"
        f"MCP_AUTH_TOKEN={TOKEN}\n"
        f"QUERY_LOG_PATH={(tmp_path / 'queries.log').as_posix()}\n",
        encoding="utf-8",
    )
    url, httpd = _serve(create_wsgi_app(clean_env))
    yield url
    httpd.shutdown()
    for key in ENV_KEYS:  # load_dotenv wrote these into os.environ
        os.environ.pop(key, None)


def test_wsgi_health_and_auth(wsgi_url: str) -> None:
    status, _, body = request(wsgi_url, "GET", "/health")
    assert status == 200 and json.loads(body) == {"status": "ok"}
    status, headers, _ = request(wsgi_url, "POST", "/mcp", INITIALIZE)
    assert status == 401 and "bearer" in headers["www-authenticate"].lower()
    status, _, _ = request(wsgi_url, "POST", "/mcp", INITIALIZE,
                           {"Authorization": "Bearer wrong-token-" + "x" * 40})
    assert status == 401


def test_wsgi_initialize_returns_plain_json(wsgi_url: str) -> None:
    status, headers, body = request(wsgi_url, "POST", "/mcp", INITIALIZE,
                                    {"Authorization": f"Bearer {TOKEN}"})
    assert status == 200
    assert headers["content-type"].startswith("application/json")  # no event stream
    assert json.loads(body)["result"]["serverInfo"]


def test_wsgi_mcp_client_end_to_end(wsgi_url: str) -> None:
    for _ in range(2):  # a second client: no session state is needed between requests
        tools, result = anyio.run(_list_tools_and_query, f"{wsgi_url}/mcp", TOKEN)
        assert tools == EXPECTED_TOOLS
        assert ok(result)["rows"] == [[320]]


def test_wsgi_config_error_is_503_without_details(clean_env: Path) -> None:
    clean_env.write_text("DATABASE_URL=mysql+pymysql://u:S3cretPw@h/db\n", encoding="utf-8")
    url, httpd = _serve(create_wsgi_app(clean_env))  # no MCP_AUTH_TOKEN
    try:
        for method, path in (("GET", "/health"), ("POST", "/mcp")):
            status, _, body = request(url, method, path, INITIALIZE if method == "POST" else None)
            assert status == 503
            assert b"S3cretPw" not in body and b"MCP_AUTH_TOKEN" not in body
    finally:
        httpd.shutdown()
        os.environ.pop("DATABASE_URL", None)


def test_passenger_entry_point_exposes_application() -> None:
    source = (ROOT / "passenger_wsgi.py").read_text(encoding="utf-8")
    assert "application = create_wsgi_app()" in source
