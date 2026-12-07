"""Tests for multi-database mode (DB_<NAME>_URL): one server, several databases.

Two SQLite databases stand in for e.g. the Oracle ERP and a MySQL shop database.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import create_sample_db  # noqa: E402
from mcp import Client, StdioServerParameters  # noqa: E402
from server import (  # noqa: E402
    ConfigError,
    MultiService,
    build_http_app,
    create_server_from_env,
    databases_from_env,
)
from test_server import EXPECTED_TOOLS, error_text, ok  # noqa: E402

MULTI_TOOLS = EXPECTED_TOOLS | {"list_databases"}


@pytest.fixture(scope="module")
def dbs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    folder = tmp_path_factory.mktemp("multi")
    shop = create_sample_db.build(folder / "shop.db")
    support = folder / "support.db"
    with sqlite3.connect(support) as conn:
        conn.execute("CREATE TABLE tickets (ticket_id INTEGER PRIMARY KEY, subject TEXT, "
                     "status TEXT)")
        conn.executemany("INSERT INTO tickets (subject, status) VALUES (?, ?)",
                         [("Late delivery", "open"), ("Refund", "closed"),
                          ("Wrong size", "open")])
    notes = folder / "business_notes_support.md"
    notes.write_text("# Support notes\nAn open ticket has status = 'open'.\n",
                     encoding="utf-8")
    shared_notes = folder / "business_notes.md"
    shared_notes.write_text("# Shared notes\nrevenue excludes cancelled orders\n",
                            encoding="utf-8")
    return {"shop": shop, "support": support, "support_notes": notes,
            "shared_notes": shared_notes, "folder": folder}


def env_for(dbs: dict[str, Path], **extra: str) -> dict[str, str]:
    env = {
        "DB_SHOP_URL": f"sqlite:///{dbs['shop'].as_posix()}",
        "DB_SHOP_DESCRIPTION": "Web shop: customers, orders, products",
        "DB_SUPPORT_URL": f"sqlite:///{dbs['support'].as_posix()}",
        "DB_SUPPORT_BUSINESS_NOTES_PATH": str(dbs["support_notes"]),
        "BUSINESS_NOTES_PATH": str(dbs["shared_notes"]),
        "QUERY_LOG_PATH": str(dbs["folder"] / "queries.log"),
        "SERVER_NAME": "company-data",
    }
    env.update(extra)
    return env


def call(env: dict[str, str], name: str, args: dict[str, Any] | None = None) -> Any:
    server = create_server_from_env(env).server

    async def go() -> Any:
        async with Client(server) as client:
            return await client.call_tool(name, args or {})

    return anyio.run(go)


# ------------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------------


def test_databases_from_env(dbs: dict[str, Path]) -> None:
    entries = databases_from_env(env_for(dbs, DB_SHOP_ALLOWED_TABLES="orders,customers"))
    assert [e.name for e in entries] == ["shop", "support"]
    shop, support = entries
    assert shop.description == "Web shop: customers, orders, products"
    assert shop.settings.allowed_tables == ("orders", "customers")
    assert support.settings.allowed_tables == ()  # per database, never shared
    assert support.settings.business_notes_path == dbs["support_notes"]
    assert shop.settings.business_notes_path == dbs["shared_notes"]  # falls back
    assert shop.settings.server_name == "company-data"


def test_single_database_mode_is_unchanged(dbs: dict[str, Path]) -> None:
    assert databases_from_env({"DATABASE_URL": "sqlite:///x.db"}) == []
    setup = create_server_from_env({"DATABASE_URL": f"sqlite:///{dbs['shop'].as_posix()}"})

    async def tools() -> set[str]:
        async with Client(setup.server) as client:
            return {t.name for t in (await client.list_tools()).tools}

    assert anyio.run(tools) == EXPECTED_TOOLS


def test_configuration_errors(dbs: dict[str, Path]) -> None:
    with pytest.raises(ConfigError, match="Both DATABASE_URL and DB_"):
        databases_from_env(env_for(dbs, DATABASE_URL="sqlite:///x.db"))
    with pytest.raises(ConfigError, match=r"Database 'bad' \(DB_BAD_URL\)"):
        databases_from_env(env_for(dbs, DB_BAD_URL="postgresql://u:p@h/db"))
    with pytest.raises(ConfigError, match="used twice"):
        databases_from_env({"DB_ERP_URL": "sqlite:///a.db", "DB_erp_URL": "sqlite:///b.db"})
    # an empty DB_<NAME>_URL line is ignored
    assert [e.name for e in databases_from_env(env_for(dbs, DB_OLD_URL=""))] == [
        "shop", "support"]


def test_passwords_are_not_in_the_summary() -> None:
    setup = create_server_from_env({
        "DB_ERP_URL": "oracle+oracledb://ro:S3cretPw@h:1521/?service_name=x",
        "DB_WEB_URL": "mysql+pymysql://ro:An0therPw@h:3306/web",
    })
    assert "S3cretPw" not in setup.summary and "An0therPw" not in setup.summary
    assert "erp=" in setup.summary and "web=" in setup.summary


# ------------------------------------------------------------------------------------
# Tools
# ------------------------------------------------------------------------------------


def test_tools_and_instructions(dbs: dict[str, Path]) -> None:
    server = create_server_from_env(env_for(dbs)).server

    async def go() -> Any:
        async with Client(server) as client:
            return await client.list_tools(), client.instructions

    tools, instructions = anyio.run(go)
    assert {t.name for t in tools.tools} == MULTI_TOOLS
    for tool in tools.tools:
        if tool.name != "list_databases":
            assert "database" in tool.input_schema["required"], tool.name
    assert "- shop (sqlite): Web shop" in instructions
    assert "- support (sqlite)" in instructions


def test_list_databases(dbs: dict[str, Path]) -> None:
    result = ok(call(env_for(dbs, DB_SHOP_ALLOWED_TABLES="orders"), "list_databases"))
    assert result["databases"] == [
        {"name": "shop", "dialect": "sqlite",
         "description": "Web shop: customers, orders, products", "allowed_tables": "orders"},
        {"name": "support", "dialect": "sqlite"},
    ]


def test_queries_go_to_the_named_database(dbs: dict[str, Path]) -> None:
    env = env_for(dbs)
    shop = ok(call(env, "run_query", {"database": "shop",
                                      "sql": "SELECT COUNT(*) FROM orders"}))
    support = ok(call(env, "run_query", {"database": "SUPPORT",  # case-insensitive
                                         "sql": "SELECT COUNT(*) FROM tickets"}))
    assert shop["rows"] == [[320]] and support["rows"] == [[3]]
    tables = ok(call(env, "list_tables", {"database": "support"}))
    assert [t["name"] for t in tables["tables"]] == ["tickets"]
    described = ok(call(env, "describe_table", {"database": "support", "table": "tickets"}))
    assert described["primary_key"] == ["ticket_id"]
    info = ok(call(env, "get_database_info", {"database": "shop"}))
    assert info["dialect"] == "sqlite"


def test_each_database_has_its_own_notes(dbs: dict[str, Path]) -> None:
    env = env_for(dbs)
    assert "open ticket" in ok(call(env, "get_business_notes", {"database": "support"}))
    assert "Shared notes" in ok(call(env, "get_business_notes", {"database": "shop"}))


def test_unknown_database_is_a_friendly_error(dbs: dict[str, Path]) -> None:
    message = error_text(call(env_for(dbs), "run_query",
                              {"database": "shopp", "sql": "SELECT 1"}))
    assert "Unknown database 'shopp'" in message
    assert "Did you mean 'shop'?" in message
    assert "shop, support" in message


def test_rules_stay_per_database(dbs: dict[str, Path]) -> None:
    env = env_for(dbs, DB_SHOP_ALLOWED_TABLES="orders")
    # ALLOWED_TABLES of 'shop' does not leak to 'support', and vice versa
    assert "not available" in error_text(call(
        env, "run_query", {"database": "shop", "sql": "SELECT * FROM customers"}))
    ok(call(env, "run_query", {"database": "support", "sql": "SELECT * FROM tickets"}))
    # read-only checks apply to every database
    for name in ("shop", "support"):
        assert "Query rejected" in error_text(call(
            env, "run_query", {"database": name, "sql": "DELETE FROM orders"}))


def test_query_log_names_the_database(dbs: dict[str, Path], tmp_path: Path) -> None:
    log = tmp_path / "multi.log"
    env = env_for(dbs, QUERY_LOG_PATH=str(log))
    call(env, "run_query", {"database": "support", "sql": "SELECT 1"})
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["database"] == "support" and entry["status"] == "ok"


def test_multi_service_without_name_uses_the_only_database(dbs: dict[str, Path]) -> None:
    entries = databases_from_env({"DB_ONLY_URL": f"sqlite:///{dbs['shop'].as_posix()}"})
    multi = MultiService(entries)
    assert multi.get(None) is multi.services["only"]


def test_http_app_builds_in_multi_mode(dbs: dict[str, Path]) -> None:
    setup = create_server_from_env(env_for(dbs, MCP_AUTH_TOKEN="t" * 40))
    build_http_app(setup.server, setup.settings)
    build_http_app(setup.server, setup.settings, stateless=True)


def test_stdio_server_in_multi_mode(dbs: dict[str, Path], tmp_path: Path) -> None:
    """`python server.py` with DB_<NAME>_URL settings, as Claude Desktop would start it."""
    # DATABASE_URL="" keeps a DATABASE_URL from the project's .env out of this test
    env = env_for(dbs, QUERY_LOG_PATH=str(tmp_path / "stdio.log"), DATABASE_URL="")
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")],
                                   env=env, cwd=str(tmp_path))

    async def go() -> tuple[set[str], Any]:
        async with Client(params) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            result = await client.call_tool(
                "run_query", {"database": "support",
                              "sql": "SELECT COUNT(*) FROM tickets WHERE status = 'open'"})
            return tools, result

    tools, result = anyio.run(go)
    assert tools == MULTI_TOOLS
    assert ok(result)["rows"] == [[2]]
