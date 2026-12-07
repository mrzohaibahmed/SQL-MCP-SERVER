"""Check a running HTTP-mode server from the outside (tunnel, proxy or hosting URL).

    python check_endpoint.py https://example.trycloudflare.com
    python check_endpoint.py https://mcp.example.com/mcp --wait 30

Runs four checks and exits 0 only if all pass:
  1. GET  /health                  -> 200 {"status": "ok"}   (no token)
  2. POST /mcp without a token     -> 401
  3. POST /mcp with a wrong token  -> 401
  4. MCP initialize + tools/list with the right token -> the 5 tools
     (6 with list_databases in multi-database mode)

The token is read from the MCP_AUTH_TOKEN environment variable or the .env file next
to this script, never from the command line (which other processes can see), and it
is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import anyio
import httpx2
from dotenv import dotenv_values
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

EXPECTED_TOOLS = {"get_database_info", "list_tables", "describe_table", "run_query",
                  "get_business_notes"}
USER_AGENT = "sql-mcp-endpoint-check/1.0"
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "endpoint-check", "version": "1"}},
}


def load_token() -> str | None:
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if not token:
        token = (dotenv_values(Path(__file__).with_name(".env")).get("MCP_AUTH_TOKEN")
                 or "").strip()
    return token or None


def _http(method: str, url: str, body: dict | None = None,
          headers: dict[str, str] | None = None, timeout: float = 20) -> tuple[int, bytes]:
    """One HTTP request; returns (status, body) for any status code."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept", "application/json, text/event-stream")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


async def _list_tools(mcp_url: str, token: str) -> set[str]:
    http_client = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}, timeout=60)
    async with http_client:
        async with Client(streamable_http_client(mcp_url, http_client=http_client)) as c:
            return {t.name for t in (await c.list_tools()).tools}


def run_checks(base_url: str, token: str, wait_seconds: float = 60) -> list[tuple[str, bool, str]]:
    """Run the four checks; return (name, passed, detail) for each."""
    base = base_url.rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    health_url, mcp_url = f"{base}/health", f"{base}/mcp"
    results: list[tuple[str, bool, str]] = []

    # 1. /health, retried while a fresh tunnel's DNS name and edge route come up
    deadline = time.monotonic() + wait_seconds
    detail = ""
    passed = False
    while True:
        try:
            status, body = _http("GET", health_url, timeout=15)
            detail = f"HTTP {status} {body[:80].decode(errors='replace')}"
            if status == 200 and json.loads(body) == {"status": "ok"}:
                passed = True
                break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            detail = f"{type(exc).__name__}: {exc}"
        if time.monotonic() > deadline:
            break
        time.sleep(3)
    results.append(("GET /health returns {\"status\":\"ok\"}", passed, detail))

    # 2. and 3. /mcp must refuse requests without the right token
    for name, headers in (
        ("POST /mcp without a token returns 401", {}),
        ("POST /mcp with a wrong token returns 401",
         {"Authorization": "Bearer " + secrets.token_urlsafe(48)}),
    ):
        try:
            status, _ = _http("POST", mcp_url, INITIALIZE, headers=headers)
            results.append((name, status == 401, f"HTTP {status}"))
        except (urllib.error.URLError, OSError) as exc:
            results.append((name, False, f"{type(exc).__name__}: {exc}"))

    # 4. a real MCP session with the right token
    try:
        tools = anyio.run(_list_tools, mcp_url, token)
        # multi-database mode adds list_databases
        ok = tools in (EXPECTED_TOOLS, EXPECTED_TOOLS | {"list_databases"})
        results.append(("MCP initialize + tools/list with the token lists the tools", ok,
                        ", ".join(sorted(tools))))
    except BaseException as exc:  # noqa: BLE001  (ExceptionGroup from anyio included)
        message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        results.append(("MCP initialize + tools/list with the token lists the tools",
                        False, f"{type(exc).__name__}: {message[:200]}"))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Check a running HTTP-mode MCP server.")
    parser.add_argument("url", help="base URL (https://host) or MCP URL (https://host/mcp)")
    parser.add_argument("--wait", type=float, default=60,
                        help="seconds to keep retrying /health (default 60)")
    args = parser.parse_args()
    token = load_token()
    if not token:
        print("FAIL  MCP_AUTH_TOKEN is not set (environment or .env)")
        return 2
    results = run_checks(args.url, token, args.wait)
    for name, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'}  {name}  [{detail}]")
    return 0 if all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
