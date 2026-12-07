"""Integration tests against real MySQL, MariaDB and SQL Server instances.

Each backend is enabled by TEST_<NAME>_URL (read-only user) and TEST_<NAME>_ADMIN_URL,
taken from the environment or from tests/integration.env, which
tests/setup_integration_dbs.py writes. Backends that aren't configured or reachable are
skipped (run `pytest -rs` to see why).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import pytest
import sqlalchemy as sa
from dotenv import dotenv_values
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server import Settings, SqlService  # noqa: E402
from test_server import EXPECTED_TOOLS, call_tool, error_text, ok  # noqa: E402

ENV = {**dotenv_values(Path(__file__).with_name("integration.env")), **os.environ}
SAMPLE_DB = ROOT / "sample_sales.db"
BACKENDS = ["mysql", "mariadb", "mssql"]
TODAY = date.today().isoformat()


# ------------------------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------------------------

_reachable: dict[str, str | None] = {}


def _check(url: str) -> str | None:
    """Return None if the database answers, else the reason it doesn't."""
    if url not in _reachable:
        try:
            engine = sa.create_engine(url)
            with engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1").scalar()
            engine.dispose()
            _reachable[url] = None
        except Exception as exc:  # noqa: BLE001
            _reachable[url] = str(exc).splitlines()[0][:200]
    return _reachable[url]


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    name = request.param
    url = ENV.get(f"TEST_{name.upper()}_URL")
    if not url:
        pytest.skip(f"TEST_{name.upper()}_URL not set (run tests/setup_integration_dbs.py)")
    reason = _check(url)
    if reason:
        pytest.skip(f"{name} not reachable: {reason}")
    return name


def ro_url(backend: str) -> str:
    return ENV[f"TEST_{backend.upper()}_URL"]


def admin_url(backend: str) -> str:
    return ENV[f"TEST_{backend.upper()}_ADMIN_URL"]


def settings_for(backend: str, tmp_path: Path, url: str | None = None,
                 **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": url or ro_url(backend),
        "query_log_path": tmp_path / "queries.log",
        "business_notes_path": ROOT / "business_notes.md",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(backend: str, tmp_path: Path) -> Settings:
    return settings_for(backend, tmp_path)


def top(backend: str, n: int, select: str, rest: str) -> str:
    """Build a top-n query in the backend's dialect (TOP vs LIMIT)."""
    if backend == "mssql":
        return f"SELECT TOP ({n}) {select} {rest}"
    return f"SELECT {select} {rest} LIMIT {n}"


def month_expr(backend: str, column: str) -> str:
    if backend == "mssql":
        return f"FORMAT({column}, 'yyyy-MM')"
    return f"DATE_FORMAT({column}, '%Y-%m')"


# ------------------------------------------------------------------------------------
# Expected answers, computed in Python from sample_sales.db (same data as mcp_test)
# ------------------------------------------------------------------------------------


def _orders() -> list[tuple[int, int, datetime, str, Decimal]]:
    with sqlite3.connect(SAMPLE_DB) as conn:
        rows = conn.execute("SELECT order_id, customer_id, order_date, status, "
                            "CAST(total_amount AS TEXT) FROM orders").fetchall()
    return [(o, c, datetime.fromisoformat(d), s, Decimal(t)) for o, c, d, s, t in rows]


def _october(include_cancelled: bool = False) -> list[tuple]:
    return [r for r in _orders() if r[2].year == 2026 and r[2].month == 10
            and (include_cancelled or r[3] != "cancelled")]


def _customer_names() -> dict[int, str]:
    with sqlite3.connect(SAMPLE_DB) as conn:
        return dict(conn.execute("SELECT customer_id, name FROM customers"))


def dec(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


# ------------------------------------------------------------------------------------
# The five tools
# ------------------------------------------------------------------------------------


def test_lists_tools(settings: Settings) -> None:
    server_settings = settings

    async def go() -> set[str]:
        from server import create_server
        async with Client(create_server(server_settings)) as client:
            return {t.name for t in (await client.list_tools()).tools}

    assert anyio.run(go) == EXPECTED_TOOLS


def test_get_database_info(backend: str, settings: Settings) -> None:
    info = ok(call_tool(settings, "get_database_info"))
    assert info["dialect"] == backend
    assert info["database"] == "mcp_test"
    assert info["current_date"] == TODAY
    version = info["server_version"]
    if backend == "mysql":
        assert version.startswith("8.") and "MariaDB" not in version
    elif backend == "mariadb":
        assert "MariaDB" in version
    else:
        assert version.startswith("16.") and "SQL Server" in version
        assert info["default_schema"] == "dbo"
    tips = " ".join(info["sql_tips"])
    assert ("SELECT TOP" in tips) == (backend == "mssql")
    assert ("LIMIT n (" in tips) == (backend != "mssql")


def test_mariadb_detected_behind_mysql_url(tmp_path: Path) -> None:
    url = ENV.get("TEST_MARIADB_URL")
    if not url or _check(url):
        pytest.skip("MariaDB not configured/reachable")
    mysql_style = url.replace("mariadb+pymysql://", "mysql+pymysql://", 1)
    settings = settings_for("mariadb", tmp_path, url=mysql_style, query_timeout_seconds=7)
    assert ok(call_tool(settings, "get_database_info"))["dialect"] == "mariadb"
    # and therefore the MariaDB timeout variable is the one that was set
    rows = ok(call_tool(settings, "run_query", {"sql": "SELECT @@max_statement_time"}))
    assert float(rows["rows"][0][0]) == 7


def test_list_tables(backend: str, settings: Settings) -> None:
    result = ok(call_tool(settings, "list_tables"))
    by_name = {t["name"].lower(): t for t in result["tables"]}
    assert set(by_name) == {"customers", "products", "orders", "order_items",
                            "type_samples", "v_order_summary"}
    assert by_name["v_order_summary"]["type"] == "view"
    orders_rows = by_name["orders"]["approx_rows"]
    if backend == "mssql":
        assert orders_rows == 320
    else:  # InnoDB statistics are estimates
        assert orders_rows is not None and 250 <= orders_rows <= 400


def test_list_tables_with_schema(backend: str, settings: Settings) -> None:
    schema = "dbo" if backend == "mssql" else "mcp_test"
    result = ok(call_tool(settings, "list_tables", {"schema": schema}))
    assert result["schema"] == schema
    assert "orders" in {t["name"].lower() for t in result["tables"]}


def test_describe_table(backend: str, settings: Settings) -> None:
    info = ok(call_tool(settings, "describe_table", {"table": "orders"}))
    cols = {c["name"]: c for c in info["columns"]}
    assert list(cols) == ["order_id", "customer_id", "order_date", "status",
                          "total_amount", "updated_at"]
    assert cols["customer_id"]["nullable"] is False
    assert cols["updated_at"]["nullable"] is True
    assert "(12, 2)" in cols["total_amount"]["type"].replace(",2", ", 2")
    assert info["primary_key"] == ["order_id"]
    assert info["foreign_keys"] == [{"columns": ["customer_id"],
                                     "references_table": "customers",
                                     "references_columns": ["customer_id"]}]
    assert len(info["sample_rows"]) == 3
    sample = info["sample_rows"][0]
    datetime.fromisoformat(sample["order_date"])  # ISO string
    assert isinstance(sample["total_amount"], (int, float))
    json.dumps(info, allow_nan=False)


def test_describe_view_and_unknown_table(backend: str, settings: Settings) -> None:
    view = ok(call_tool(settings, "describe_table", {"table": "v_order_summary"}))
    assert "customer_name" in {c["name"] for c in view["columns"]}
    assert len(view["sample_rows"]) == 3
    message = error_text(call_tool(settings, "describe_table", {"table": "order"}))
    assert "Did you mean" in message and "orders" in message


def test_business_notes(settings: Settings) -> None:
    assert "cancelled" in ok(call_tool(settings, "get_business_notes"))


# ------------------------------------------------------------------------------------
# Business questions in each dialect
# ------------------------------------------------------------------------------------


def test_top_10_customers_by_revenue_october_2026(backend: str, settings: Settings) -> None:
    revenue: dict[int, Decimal] = {}
    for _, customer_id, _, _, total in _october():
        revenue[customer_id] = revenue.get(customer_id, Decimal(0)) + total
    names = _customer_names()
    expected = [(cid, names[cid], amount) for cid, amount in
                sorted(revenue.items(), key=lambda kv: kv[1], reverse=True)[:10]]

    sql = top(backend, 10,
              "c.customer_id, c.name, SUM(o.total_amount) AS revenue",
              "FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
              "WHERE o.order_date >= '2026-10-01' AND o.order_date < '2026-11-01' "
              "AND o.status <> 'cancelled' "
              "GROUP BY c.customer_id, c.name ORDER BY revenue DESC")
    result = ok(call_tool(settings, "run_query", {"sql": sql}))
    assert result["row_count"] == 10 and result["truncated"] is False
    assert [(r[0], r[1], dec(r[2])) for r in result["rows"]] == expected


def test_top_10_orders_october_2026(backend: str, settings: Settings) -> None:
    expected = sorted(_october(), key=lambda r: (-r[4], r[0]))[:10]
    sql = top(backend, 10,
              "o.order_id, c.name AS customer, o.order_date, o.status, o.total_amount",
              "FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
              "WHERE o.order_date >= '2026-10-01' AND o.order_date < '2026-11-01' "
              "AND o.status <> 'cancelled' ORDER BY o.total_amount DESC, o.order_id")
    result = ok(call_tool(settings, "run_query", {"sql": sql}))
    assert [r[0] for r in result["rows"]] == [e[0] for e in expected]
    assert [dec(r[4]) for r in result["rows"]] == [e[4] for e in expected]
    assert [r[2] for r in result["rows"]] == [e[2].isoformat() for e in expected]


def test_monthly_revenue_with_dialect_date_functions(backend: str,
                                                     settings: Settings) -> None:
    expected: dict[str, Decimal] = {}
    for _, _, when, status, total in _orders():
        if status != "cancelled":
            key = when.strftime("%Y-%m")
            expected[key] = expected.get(key, Decimal(0)) + total
    m = month_expr(backend, "order_date")
    sql = (f"SELECT {m} AS month, SUM(total_amount) AS revenue, COUNT(*) AS orders "
           f"FROM orders WHERE status <> 'cancelled' GROUP BY {m} ORDER BY month")
    result = ok(call_tool(settings, "run_query", {"sql": sql}))
    assert {r[0]: dec(r[1]) for r in result["rows"]} == expected


def test_cte_like_unicode_and_trailing_semicolon(backend: str, settings: Settings) -> None:
    prefix = "N" if backend == "mssql" else ""
    sql = (
        "WITH oct AS (SELECT customer_id, total_amount FROM orders "
        "WHERE order_date >= '2026-10-01' AND order_date < '2026-11-01') "
        "SELECT c.name, COUNT(*) AS n FROM oct JOIN customers c "
        "ON c.customer_id = oct.customer_id WHERE c.name LIKE 'A%' "
        f"AND c.name <> {prefix}'Café ☕?' GROUP BY c.name ORDER BY c.name;"
    )
    result = ok(call_tool(settings, "run_query", {"sql": sql}))
    assert result["rows"] and all(r[0].startswith("A") for r in result["rows"])
    note = ok(call_tool(settings, "run_query", {
        "sql": f"SELECT note FROM type_samples WHERE note = {prefix}'Café ☕ naïve'"}))
    assert note["rows"] == [["Café ☕ naïve"]]


def test_nolock_hint_is_allowed_on_mssql(backend: str, settings: Settings) -> None:
    if backend != "mssql":
        pytest.skip("SQL Server only")
    sql = "SELECT COUNT(*) FROM orders WITH (NOLOCK) WHERE status = 'cancelled'"
    assert ok(call_tool(settings, "run_query", {"sql": sql}))["rows"][0][0] > 0


def test_dialect_specific_quoting(backend: str, settings: Settings) -> None:
    if backend == "mssql":
        sql = "SELECT TOP (1) [order_id], [status] AS [update] FROM [dbo].[orders]"
    else:
        sql = "SELECT `order_id`, `status` AS `update` FROM `mcp_test`.`orders` LIMIT 1"
    assert ok(call_tool(settings, "run_query", {"sql": sql}))["columns"][1] == "update"


# ------------------------------------------------------------------------------------
# Errors
# ------------------------------------------------------------------------------------


def test_friendly_errors_carry_database_text(backend: str, settings: Settings) -> None:
    message = error_text(call_tool(settings, "run_query",
                                   {"sql": "SELECT nope FROM orders"}))
    assert "nope" in message and "Fix the SQL" in message
    wrong_dialect = ("SELECT * FROM orders LIMIT 5" if backend == "mssql"
                     else "SELECT TOP 5 * FROM orders")
    message = error_text(call_tool(settings, "run_query", {"sql": wrong_dialect}))
    assert "The database returned an error" in message
    assert "syntax" in message.lower()  # the database's own text
    # plus a hint naming the right syntax for this dialect
    assert ("SELECT TOP (n)" in message) if backend == "mssql" else ("LIMIT n" in message)
    # the server keeps working
    assert ok(call_tool(settings, "run_query",
                        {"sql": top(backend, 1, "order_id", "FROM orders")}))["row_count"] == 1


def test_connection_error_is_friendly(backend: str, tmp_path: Path) -> None:
    url = sa.engine.make_url(ro_url(backend)).set(password="Wrong-Passw0rd")
    settings = settings_for(backend, tmp_path,
                            url=url.render_as_string(hide_password=False))
    message = error_text(call_tool(settings, "get_database_info"))
    assert "Could not connect" in message
    assert "user name and password" in message
    assert "Wrong-Passw0rd" not in message


# ------------------------------------------------------------------------------------
# Read-only enforcement by the database itself
# ------------------------------------------------------------------------------------


def _order_1_status(backend: str) -> str:
    engine = sa.create_engine(admin_url(backend))
    with engine.connect() as conn:
        status = conn.exec_driver_sql("SELECT status FROM orders WHERE order_id = 1").scalar()
    engine.dispose()
    return status


def test_write_statements_rejected_and_data_unchanged(backend: str,
                                                      settings: Settings) -> None:
    before = _order_1_status(backend)
    for sql in ("UPDATE orders SET status = 'x' WHERE order_id = 1",
                "DELETE FROM orders",
                "SELECT 1; DROP TABLE orders",
                "/* hi */ TRUNCATE TABLE order_items",
                "SELECT * INTO orders_copy FROM orders",
                "SELECT * FROM orders WITH (UPDLOCK)" if backend == "mssql"
                else "SELECT * FROM orders FOR UPDATE",
                "SELECT * FROM orders WITH (TABLOCKX, HOLDLOCK)" if backend == "mssql"
                else "SELECT * FROM orders LOCK IN SHARE MODE",
                "EXEC sp_who" if backend == "mssql" else "CALL some_proc()",
                "SELECT 1 /*! ; DROP TABLE orders */" if backend != "mssql"
                else "SELECT 1 DROP TABLE orders"):
        message = error_text(call_tool(settings, "run_query", {"sql": sql}))
        assert "Query rejected" in message, sql
    assert _order_1_status(backend) == before


def test_read_only_user_cannot_write(backend: str, settings: Settings) -> None:
    """Bypass the SQL checks entirely: the database user itself must refuse."""
    service = SqlService(settings)
    with service.db.read_connection() as conn:
        with pytest.raises(sa.exc.DBAPIError) as exc:
            conn.exec_driver_sql("UPDATE orders SET status = 'x' WHERE order_id = 1")
    text = str(exc.value.orig).lower()
    assert any(s in text for s in ("denied", "read only", "read-only", "permission"))


def test_session_read_only_and_rollback_with_admin_user(backend: str,
                                                        tmp_path: Path) -> None:
    """Even a user *with* write rights can't change data through the server's sessions:
    MySQL/MariaDB sessions are READ ONLY, and every connection is rolled back."""
    before = _order_1_status(backend)
    service = SqlService(settings_for(backend, tmp_path, url=admin_url(backend)))
    with service.db.read_connection() as conn:
        if backend == "mssql":
            conn.exec_driver_sql("UPDATE orders SET status = 'x' WHERE order_id = 1")
            assert conn.exec_driver_sql(
                "SELECT status FROM orders WHERE order_id = 1").scalar() == "x"
        else:
            with pytest.raises(sa.exc.DBAPIError, match="READ ONLY"):
                conn.exec_driver_sql("UPDATE orders SET status = 'x' WHERE order_id = 1")
    assert _order_1_status(backend) == before  # rolled back


# ------------------------------------------------------------------------------------
# Timeouts, truncation, ALLOWED_TABLES, JSON
# ------------------------------------------------------------------------------------


def test_timeout_is_set_on_the_session(backend: str, tmp_path: Path) -> None:
    if backend == "mssql":
        service = SqlService(settings_for(backend, tmp_path, query_timeout_seconds=9))
        with service.db.read_connection() as conn:
            assert conn.connection.dbapi_connection.timeout == 9
        return
    variable = "@@SESSION.max_execution_time" if backend == "mysql" else \
        "@@SESSION.max_statement_time"
    settings = settings_for(backend, tmp_path, query_timeout_seconds=9)
    rows = ok(call_tool(settings, "run_query", {"sql": f"SELECT {variable}"}))["rows"]
    assert float(rows[0][0]) == (9000 if backend == "mysql" else 9)


def test_slow_query_is_stopped(backend: str, tmp_path: Path) -> None:
    settings = settings_for(backend, tmp_path, query_timeout_seconds=2)
    slow = ("SELECT COUNT(*) FROM order_items a, order_items b, order_items c, "
            "order_items d WHERE a.quantity + b.quantity + c.quantity + d.quantity > 3")
    service = SqlService(settings)
    started = datetime.now()
    with pytest.raises(Exception) as exc:
        service.run_query(slow)
    elapsed = (datetime.now() - started).total_seconds()
    assert "time limit" in str(exc.value), str(exc.value)
    assert elapsed < 15
    # the same service (and connection pool) still works afterwards
    assert service.run_query(top(backend, 1, "order_id", "FROM orders"))["row_count"] == 1


def test_truncation_and_pool_health(backend: str, tmp_path: Path) -> None:
    service = SqlService(settings_for(backend, tmp_path, max_rows=5))
    result = service.run_query("SELECT * FROM order_items ORDER BY order_item_id")
    assert result["row_count"] == 5 and result["truncated"] is True
    assert [r[0] for r in result["rows"]] == [1, 2, 3, 4, 5]
    exact = service.run_query(top(backend, 5, "order_item_id", "FROM order_items"))
    assert exact["row_count"] == 5 and exact["truncated"] is False
    for _ in range(3):  # streamed result was closed cleanly; connection is reusable
        assert service.run_query("SELECT COUNT(*) FROM orders")["rows"] == [[320]]


@pytest.fixture
def restricted(backend: str, tmp_path: Path) -> Settings:
    tables = ("dbo.customers", "orders") if backend == "mssql" else ("customers", "orders")
    return settings_for(backend, tmp_path, allowed_tables=tables)


def test_allowed_tables(backend: str, restricted: Settings) -> None:
    names = {t["name"].lower() for t in ok(call_tool(restricted, "list_tables"))["tables"]}
    assert names == {"customers", "orders"}
    assert "not found" in error_text(call_tool(restricted, "describe_table",
                                               {"table": "products"}))
    schema = "dbo" if backend == "mssql" else "mcp_test"
    allowed = [
        "SELECT COUNT(*) FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
        f"SELECT COUNT(*) FROM {schema}.orders",
        "SELECT COUNT(*) FROM orders WHERE customer_id IN (SELECT customer_id FROM customers)",
    ]
    rejected = [
        "SELECT * FROM products",
        "SELECT * FROM orders o JOIN order_items i ON i.order_id = o.order_id",
        "SELECT * FROM v_order_summary",
        "SELECT * FROM INFORMATION_SCHEMA.TABLES",
        "SELECT (SELECT COUNT(*) FROM type_samples) AS n",
    ]
    if backend == "mssql":
        allowed.append("SELECT COUNT(*) FROM [dbo].[customers]")
        rejected += ["SELECT * FROM sys.tables", "SELECT * FROM mcp_test.dbo.orders"]
    else:
        allowed.append("SELECT COUNT(*) FROM `customers`")
        rejected += ["SELECT * FROM mysql.user", "SELECT * FROM other_db.orders"]
    for sql in allowed:
        ok(call_tool(restricted, "run_query", {"sql": sql}))
    for sql in rejected:
        assert "Query rejected" in error_text(
            call_tool(restricted, "run_query", {"sql": sql})), sql


def test_json_conversion_of_real_column_types(backend: str, settings: Settings) -> None:
    result = ok(call_tool(settings, "run_query",
                          {"sql": "SELECT * FROM type_samples ORDER BY id"}))
    json.dumps(result, allow_nan=False)
    row = dict(zip(result["columns"], result["rows"][0]))
    assert row["amount"] == 1234.5
    assert row["big_amount"] == "12345678901234567890.1234567890"
    assert row["ratio"] == 0.25
    assert row["happened_on"] == "2026-10-15"
    assert row["happened_at"] == "2026-10-15T13:45:30"
    assert row["start_time"] == "09:30:00"
    assert row["guid"].replace("-", "").lower() == "12345678123456781234567812345678"
    assert row["payload"] == "0xdeadbeef"
    assert row["note"] == "Café ☕ naïve"


def test_query_log(backend: str, settings: Settings) -> None:
    service = SqlService(settings)
    service.run_query("SELECT COUNT(*) FROM customers")
    with pytest.raises(Exception):
        service.run_query("SELECT nope FROM customers")
    entries = [json.loads(x) for x in
               settings.query_log_path.read_text(encoding="utf-8").splitlines()]
    assert [e["status"] for e in entries] == ["ok", "error"]
    assert entries[0]["row_count"] == 1 and "nope" in entries[1]["error"]
    assert "mcp_test_ro" not in json.dumps(entries)  # no URL/credentials in the log


# ------------------------------------------------------------------------------------
# End to end over stdio
# ------------------------------------------------------------------------------------


def test_stdio_end_to_end(backend: str, tmp_path: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env={"DATABASE_URL": ro_url(backend), "SERVER_NAME": f"{backend}-test",
             "QUERY_LOG_PATH": str(tmp_path / "stdio.log")},
        cwd=str(tmp_path),
    )

    async def go() -> tuple[set[str], Any, Any]:
        async with Client(params) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            info = await client.call_tool("get_database_info", {})
            query = await client.call_tool("run_query", {"sql": top(
                backend, 10, "order_id", "FROM orders ORDER BY total_amount DESC")})
            return tools, info, query

    tools, info, query = anyio.run(go)
    assert tools == EXPECTED_TOOLS
    assert ok(info)["dialect"] == backend
    assert ok(query)["row_count"] == 10
