"""Tests for server.py, run against a fresh copy of the SQLite sample database.

Run from the project folder:  python -m pytest -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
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
    Settings,
    SqlService,
    TablePolicy,
    UnsafeQueryError,
    check_table_access,
    create_server,
    prepare_query,
    to_json_safe,
    tokenize,
    wrong_dialect_hint,
)

EXPECTED_TOOLS = {
    "get_database_info",
    "list_tables",
    "describe_table",
    "run_query",
    "get_business_notes",
}

TOP_CUSTOMERS_SQL = """
-- Top 10 customers by revenue, October 2026 (revenue excludes cancelled orders)
SELECT c.customer_id, c.name, ROUND(SUM(o.total_amount), 2) AS revenue
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
WHERE o.order_date >= '2026-10-01' AND o.order_date < '2026-11-01'
  AND o.status <> 'cancelled'
GROUP BY c.customer_id, c.name
ORDER BY revenue DESC
LIMIT 10;
"""

TOP_ORDERS_SQL = """
SELECT o.order_id, c.name AS customer, o.order_date, o.status, o.total_amount
FROM orders o JOIN customers c ON c.customer_id = o.customer_id
WHERE o.order_date >= '2026-10-01' AND o.order_date < '2026-11-01'
  AND o.status <> 'cancelled'
ORDER BY o.total_amount DESC, o.order_id
LIMIT 10
"""


# ------------------------------------------------------------------------------------
# Fixtures and helpers
# ------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def sample_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return create_sample_db.build(tmp_path_factory.mktemp("db") / "sample_sales.db")


def make_settings(db: Path, tmp_path: Path, **overrides: Any) -> Settings:
    notes = tmp_path / "business_notes.md"
    if not notes.exists():
        notes.write_text("# Notes\nrevenue = orders.total_amount, exclude cancelled\n",
                         encoding="utf-8")
    values: dict[str, Any] = {
        "database_url": f"sqlite:///{db.as_posix()}",
        "query_log_path": tmp_path / "queries.log",
        "business_notes_path": notes,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(sample_db: Path, tmp_path: Path) -> Settings:
    return make_settings(sample_db, tmp_path)


@pytest.fixture
def service(settings: Settings) -> SqlService:
    return SqlService(settings)


def call_tool(settings: Settings, name: str, args: dict[str, Any] | None = None) -> Any:
    """Call a tool through a real in-process MCP client; return the CallToolResult."""
    server = create_server(settings)

    async def go() -> Any:
        async with Client(server) as client:
            return await client.call_tool(name, args or {})

    return anyio.run(go)


def ok(result: Any) -> Any:
    """Assert a tool call succeeded and return its structured (or text) result."""
    assert not result.is_error, result.content[0].text
    if result.structured_content is not None:
        sc = result.structured_content
        return sc["result"] if set(sc) == {"result"} else sc
    return result.content[0].text


def error_text(result: Any) -> str:
    assert result.is_error, "expected the tool call to fail"
    return result.content[0].text


def raw_rows(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(sql, params).fetchall()


# ------------------------------------------------------------------------------------
# Tools
# ------------------------------------------------------------------------------------


def test_tools_are_listed_with_descriptions(settings: Settings) -> None:
    server = create_server(settings)

    async def go() -> Any:
        async with Client(server) as client:
            return await client.list_tools()

    tools = {t.name: t for t in anyio.run(go).tools}
    assert set(tools) == EXPECTED_TOOLS
    for tool in tools.values():
        assert tool.description and len(tool.description) > 40
        assert tool.annotations and tool.annotations.read_only_hint is True
    assert "FIRST" in tools["get_database_info"].description
    assert "TOP" in tools["get_database_info"].description
    assert "LIMIT" in tools["get_database_info"].description


def test_get_database_info(settings: Settings) -> None:
    info = ok(call_tool(settings, "get_database_info"))
    assert info["dialect"] == "sqlite"
    assert info["database"] == "sample_sales.db"
    assert info["server_version"].count(".") >= 1
    assert info["current_date"] == date.today().isoformat()
    assert info["max_rows"] == 500
    assert info["sql_tips"]


def test_list_tables(settings: Settings, sample_db: Path) -> None:
    result = ok(call_tool(settings, "list_tables"))
    by_name = {t["name"]: t for t in result["tables"]}
    assert {"customers", "products", "orders", "order_items", "v_order_summary"} == set(
        by_name
    )
    assert by_name["v_order_summary"]["type"] == "view"
    expected_orders = raw_rows(sample_db, "SELECT COUNT(*) FROM orders")[0][0]
    assert by_name["orders"]["approx_rows"] == expected_orders == 320
    assert by_name["customers"]["approx_rows"] == 30


def test_describe_table(settings: Settings) -> None:
    info = ok(call_tool(settings, "describe_table", {"table": "orders"}))
    cols = {c["name"]: c for c in info["columns"]}
    assert set(cols) == {"order_id", "customer_id", "order_date", "status",
                         "total_amount", "updated_at"}
    assert cols["customer_id"]["nullable"] is False
    assert cols["updated_at"]["nullable"] is True
    assert "NUMERIC" in cols["total_amount"]["type"]
    assert info["primary_key"] == ["order_id"]
    assert info["foreign_keys"] == [
        {"columns": ["customer_id"], "references_table": "customers",
         "references_columns": ["customer_id"]}
    ]
    assert len(info["sample_rows"]) == 3
    assert set(info["sample_rows"][0]) == set(cols)


def test_describe_table_is_case_insensitive_and_suggests(settings: Settings) -> None:
    assert ok(call_tool(settings, "describe_table", {"table": "ORDERS"}))["table"] == "orders"
    message = error_text(call_tool(settings, "describe_table", {"table": "order"}))
    assert "not found" in message and "orders" in message


def test_run_query_shape(settings: Settings) -> None:
    result = ok(call_tool(settings, "run_query",
                          {"sql": "SELECT customer_id, name FROM customers ORDER BY 1"}))
    assert result["columns"] == ["customer_id", "name"]
    assert result["row_count"] == 30 == len(result["rows"])
    assert result["rows"][0] == [1, "Acme Corporation"]
    assert result["truncated"] is False
    assert isinstance(result["execution_ms"], (int, float))


def test_get_business_notes(settings: Settings) -> None:
    text = ok(call_tool(settings, "get_business_notes"))
    assert "revenue = orders.total_amount" in text


def test_bundled_business_notes_template_exists() -> None:
    text = (ROOT / "business_notes.md").read_text(encoding="utf-8")
    assert "cancelled" in text and "Revenue" in text


def test_missing_business_notes_is_friendly(sample_db: Path, tmp_path: Path) -> None:
    settings = make_settings(sample_db, tmp_path,
                             business_notes_path=tmp_path / "missing.md")
    assert "No business notes file" in ok(call_tool(settings, "get_business_notes"))


# ------------------------------------------------------------------------------------
# Business questions: results checked against an independent Python computation
# ------------------------------------------------------------------------------------


def _october_orders(db: Path) -> list[tuple[int, int, str, str, Decimal]]:
    rows = raw_rows(db, "SELECT order_id, customer_id, order_date, status, "
                        "CAST(total_amount AS TEXT) FROM orders")
    out = []
    for order_id, customer_id, order_date, status, total in rows:
        when = datetime.fromisoformat(order_date)
        if when.year == 2026 and when.month == 10 and status != "cancelled":
            out.append((order_id, customer_id, order_date, status, Decimal(total)))
    return out


def test_top_10_customers_by_revenue_october_2026(settings: Settings,
                                                   sample_db: Path) -> None:
    names = dict(raw_rows(sample_db, "SELECT customer_id, name FROM customers"))
    revenue: dict[int, Decimal] = {}
    for _, customer_id, _, _, total in _october_orders(sample_db):
        revenue[customer_id] = revenue.get(customer_id, Decimal(0)) + total
    expected = sorted(revenue.items(), key=lambda kv: kv[1], reverse=True)[:10]

    result = ok(call_tool(settings, "run_query", {"sql": TOP_CUSTOMERS_SQL}))
    assert result["columns"] == ["customer_id", "name", "revenue"]
    assert result["row_count"] == 10
    got = [(row[0], row[1], Decimal(str(row[2]))) for row in result["rows"]]
    assert got == [(cid, names[cid], amount) for cid, amount in expected]
    # cancelled orders really are excluded: including them changes the answer
    with_cancelled = raw_rows(
        sample_db,
        "SELECT SUM(total_amount) FROM orders WHERE order_date >= '2026-10-01' "
        "AND order_date < '2026-11-01' AND customer_id = ?", (expected[0][0],))[0][0]
    assert Decimal(str(with_cancelled)).quantize(Decimal("0.01")) >= expected[0][1]


def test_top_10_orders_october_2026(settings: Settings, sample_db: Path) -> None:
    expected = sorted(_october_orders(sample_db), key=lambda r: (-r[4], r[0]))[:10]
    result = ok(call_tool(settings, "run_query", {"sql": TOP_ORDERS_SQL}))
    assert result["row_count"] == 10
    assert [r[0] for r in result["rows"]] == [e[0] for e in expected]
    assert [Decimal(str(r[4])) for r in result["rows"]] == [e[4] for e in expected]
    assert all(r[2].startswith("2026-10") for r in result["rows"])
    assert all(r[3] != "cancelled" for r in result["rows"])


def test_sample_data_shape(sample_db: Path) -> None:
    by_month = dict(raw_rows(sample_db, "SELECT substr(order_date, 1, 7), COUNT(*) "
                                        "FROM orders GROUP BY 1"))
    assert set(by_month) == {"2026-09", "2026-10", "2026-11"}
    assert by_month["2026-10"] > by_month["2026-09"] and by_month["2026-10"] > by_month[
        "2026-11"]
    cancelled = raw_rows(sample_db, "SELECT COUNT(*) FROM orders WHERE status = "
                                    "'cancelled' AND order_date LIKE '2026-10%'")[0][0]
    assert cancelled > 0
    mismatched = raw_rows(sample_db, """
        SELECT COUNT(*) FROM orders o WHERE ABS(o.total_amount -
          (SELECT SUM(line_total) FROM order_items i WHERE i.order_id = o.order_id)) > 0.001
    """)[0][0]
    assert mismatched == 0


# ------------------------------------------------------------------------------------
# Read-only safety
# ------------------------------------------------------------------------------------

WRITE_STATEMENTS = [
    "INSERT INTO customers (name, email, country, created_at) VALUES ('x','y','z','d')",
    "insert into customers select * from customers",
    "UPDATE orders SET status = 'cancelled'",
    "update orders set total_amount = 0 where order_id = 1",
    "DELETE FROM orders",
    "DROP TABLE orders",
    "drop table if exists orders",
    "ALTER TABLE orders ADD COLUMN x INT",
    "CREATE TABLE evil (id INT)",
    "TRUNCATE TABLE orders",
    "MERGE INTO orders USING customers ON 1=1 WHEN MATCHED THEN DELETE",
    "GRANT ALL ON orders TO bob",
    "REVOKE SELECT ON orders FROM bob",
    "EXEC sp_who",
    "EXECUTE ('DROP TABLE orders')",
    "CALL do_something()",
    "REPLACE INTO customers VALUES (1)",
    "LOAD DATA INFILE '/etc/passwd' INTO TABLE customers",
    "HANDLER orders OPEN",
    "LOCK TABLES orders WRITE",
    "SET @x = 1",
    "PRAGMA writable_schema = ON",
    "ATTACH DATABASE 'x.db' AS x",
    # write keywords after a valid SELECT start
    "SELECT * INTO backup_orders FROM orders",
    "SELECT * FROM orders FOR UPDATE",
    "WITH x AS (SELECT 1) DELETE FROM orders",
    "WITH x AS (SELECT 1) UPDATE orders SET status = 'x'",
    "SELECT 1 UPDATE orders SET status = 'x'",  # T-SQL allows statements without ';'
    "SELECT * FROM orders INTO OUTFILE '/tmp/x'",
    "SELECT * FROM orders WITH (UPDLOCK)",  # SQL Server lock hints
    "SELECT * FROM orders WITH (TABLOCKX, HOLDLOCK)",
    "SELECT * FROM orders LOCK IN SHARE MODE",
    # multiple statements
    "SELECT 1; DROP TABLE orders",
    "SELECT 1; SELECT 2",
    "SELECT 1;;",
    "SELECT 1; DELETE FROM orders;",
    # statements hidden in / behind comments
    "/* harmless */ DELETE FROM orders",
    "-- just a comment\nDELETE FROM orders",
    "SELECT 1 /* ; */ ; DELETE FROM orders",
    "SELECT 1 -- comment\n; DROP TABLE orders",
    "/* SELECT */ DROP TABLE orders",
    "SELECT 1 /* unterminated",
    # empty
    "",
    "   ",
    "-- only a comment",
    ";",
]


@pytest.mark.parametrize("sql", WRITE_STATEMENTS)
def test_write_statements_are_rejected(sql: str) -> None:
    for family in ("sqlite", "mysql", "mssql", "oracle"):
        with pytest.raises(UnsafeQueryError):
            prepare_query(sql, family)


def test_write_rejected_through_tool_and_db_unchanged(settings: Settings,
                                                      sample_db: Path) -> None:
    before = raw_rows(sample_db, "SELECT COUNT(*), SUM(total_amount) FROM orders")
    for sql in ("DELETE FROM orders", "SELECT 1; DROP TABLE orders",
                "/* x */ UPDATE orders SET total_amount = 0",
                "-- c\nDROP TABLE customers"):
        message = error_text(call_tool(settings, "run_query", {"sql": sql}))
        assert "Query rejected" in message
    assert raw_rows(sample_db, "SELECT COUNT(*), SUM(total_amount) FROM orders") == before


@pytest.mark.parametrize("sql", [
    "SELECT SLEEP(30)",
    "SELECT name, sleep(5) FROM customers",
    "SELECT BENCHMARK(1000000000, MD5('x'))",
    "SELECT GET_LOCK('x', 10)",
    "SELECT RELEASE_LOCK('x')",
    "SELECT RELEASE_ALL_LOCKS()",
    "SELECT * FROM orders FOR SHARE",
    "SELECT * FROM orders LOCK IN SHARE MODE",
])
def test_disruptive_reads_are_rejected(sql: str) -> None:
    """Read-only, but they could slow down or block the live website's database."""
    with pytest.raises(UnsafeQueryError, match="is not allowed"):
        prepare_query(sql, "mysql")


def test_disruptive_words_fine_in_strings_and_names() -> None:
    prepare_query("SELECT 'sleep' AS w, market_share, sleep_hours FROM t", "mysql")
    prepare_query("SELECT `share` FROM t", "mysql")


def test_mysql_specific_tricks_are_rejected() -> None:
    tricks = [
        "SELECT 1 /*! ; DROP TABLE orders */",  # executable comment
        "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
        "SELECT 1 /*M! , (SELECT 1) */",
        "SELECT 1 #\n; DROP TABLE orders",
        # MySQL: "--x" is not a comment, so the DROP really would run.
        "SELECT 1 --x; DROP TABLE orders",
        # backslash-escaped quote hides code under one interpretation only
        "SELECT 'a\\'' ; DELETE FROM orders; SELECT '",
        "SELECT \"a\\\"\" ; DELETE FROM orders; SELECT \"",
    ]
    for sql in tricks:
        with pytest.raises(UnsafeQueryError):
            prepare_query(sql, "mysql")


def test_engine_level_read_only_layer(service: SqlService, sample_db: Path) -> None:
    """Even if the SQL checks were bypassed, the SQLite session is query_only."""
    import sqlalchemy as sa

    with service.db.read_connection() as conn:
        with pytest.raises(sa.exc.OperationalError, match="readonly|read-only|query_only"):
            conn.exec_driver_sql("DELETE FROM orders")
    assert raw_rows(sample_db, "SELECT COUNT(*) FROM orders")[0][0] == 320


ALLOWED_QUERIES = [
    "SELECT order_id, updated_at FROM orders",
    "SELECT created_by FROM products",
    "select updated_at, created_at from customers where updated_at is null",
    "SELECT * FROM orders WHERE status = 'update'",  # keyword inside a string
    "SELECT 'DROP TABLE orders; DELETE' AS harmless",
    "SELECT 'it''s -- not a comment' AS s",
    "SELECT 1 -- DROP TABLE orders",  # keyword only inside a comment
    "/* DELETE */ SELECT 1",
    "SELECT 1;",  # single trailing semicolon
    "SELECT 1; -- trailing comment",
    "WITH oct AS (SELECT * FROM orders WHERE order_date >= '2026-10-01') "
    "SELECT COUNT(*) FROM oct",
    "SELECT REPLACE(name, 'Inc', 'Incorporated') FROM customers",
    "SELECT order_id AS settled, status AS deleted_flag FROM orders",
    "SELECT o.updated_at AS last_update FROM orders o",
]


@pytest.mark.parametrize("sql", ALLOWED_QUERIES)
def test_read_queries_are_allowed(sql: str, service: SqlService) -> None:
    for family in ("sqlite", "mysql", "mssql", "oracle"):
        prepare_query(sql, family)
    result = service.run_query(sql)
    assert result["row_count"] >= 0


def test_trailing_semicolon_is_cut_off() -> None:
    to_run, _ = prepare_query("SELECT 1 ; -- done", "sqlite")
    assert to_run == "SELECT 1"


def test_mysql_dialect_specific_lexing() -> None:
    # "1--1" is arithmetic in MySQL; "# ..." is a comment; backticks quote names.
    prepare_query("SELECT 1--1", "mysql")
    prepare_query("SELECT `update`, 2 # DROP TABLE x\nFROM t", "mysql")
    prepare_query("SELECT DATE_FORMAT(order_date, '%Y-%m') FROM orders", "mysql")
    # SQL Server: [brackets] quote names and #temp is a name, not a comment.
    prepare_query("SELECT [delete], [order] FROM [dbo].[orders]", "mssql")
    with pytest.raises(UnsafeQueryError):
        prepare_query("SELECT * FROM #temp; DROP TABLE x", "mssql")


def test_wrong_dialect_hints() -> None:
    def hint(sql: str, family: str) -> str:
        return wrong_dialect_hint(tokenize(sql, family), family)

    assert "SELECT TOP (n)" in hint("SELECT * FROM orders LIMIT 5", "mssql")
    assert "GETDATE()" in hint("SELECT NOW()", "mssql")
    assert "LIMIT n" in hint("SELECT TOP 5 * FROM orders", "mysql")
    assert "DATE_ADD" in hint("SELECT DATEADD(day, 1, order_date) FROM orders", "mysql")
    assert hint("SELECT * FROM orders LIMIT 5", "mysql") == ""
    assert hint("SELECT TOP (5) * FROM orders", "mssql") == ""
    assert hint("SELECT 1", "sqlite") == ""


def test_settings_accept_string_paths(sample_db: Path, tmp_path: Path) -> None:
    settings = Settings(database_url=f"sqlite:///{sample_db.as_posix()}",
                        query_log_path=str(tmp_path / "q.log"),
                        business_notes_path=str(tmp_path / "missing.md"),
                        allowed_tables=["orders"])  # type: ignore[arg-type]
    assert isinstance(settings.query_log_path, Path)
    assert settings.allowed_tables == ("orders",)
    SqlService(settings).run_query("SELECT 1")
    assert (tmp_path / "q.log").exists()


def test_friendly_database_error(settings: Settings) -> None:
    message = error_text(call_tool(settings, "run_query",
                                   {"sql": "SELECT no_such_column FROM orders"}))
    assert "no such column" in message
    assert "Fix the SQL" in message


def test_query_timeout(sample_db: Path, tmp_path: Path) -> None:
    settings = make_settings(sample_db, tmp_path, query_timeout_seconds=1)
    slow = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n "
            "WHERE i < 1000000000) SELECT COUNT(*) FROM n")
    message = error_text(call_tool(settings, "run_query", {"sql": slow}))
    assert "time limit" in message
    # the server keeps working afterwards
    assert ok(call_tool(settings, "run_query", {"sql": "SELECT 1"}))["rows"] == [[1]]


# ------------------------------------------------------------------------------------
# Truncation
# ------------------------------------------------------------------------------------


def test_truncation(sample_db: Path, tmp_path: Path) -> None:
    settings = make_settings(sample_db, tmp_path, max_rows=5)
    sql = "SELECT order_id FROM orders ORDER BY order_id"
    result = ok(call_tool(settings, "run_query", {"sql": sql}))
    assert result["row_count"] == 5
    assert result["rows"] == [[1], [2], [3], [4], [5]]
    assert result["truncated"] is True
    assert "note" in result


def test_no_truncation_when_exactly_max_rows(sample_db: Path, tmp_path: Path) -> None:
    settings = make_settings(sample_db, tmp_path, max_rows=5)
    result = ok(call_tool(settings, "run_query",
                          {"sql": "SELECT order_id FROM orders LIMIT 5"}))
    assert result["row_count"] == 5
    assert result["truncated"] is False


def test_sql_is_not_rewritten(sample_db: Path, tmp_path: Path) -> None:
    settings = make_settings(sample_db, tmp_path, max_rows=3)
    service = SqlService(settings)
    service.run_query("SELECT order_id FROM orders")
    entry = json.loads(settings.query_log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["sql"] == "SELECT order_id FROM orders"  # no LIMIT/TOP added


# ------------------------------------------------------------------------------------
# ALLOWED_TABLES
# ------------------------------------------------------------------------------------


@pytest.fixture
def restricted(sample_db: Path, tmp_path: Path) -> Settings:
    return make_settings(sample_db, tmp_path, allowed_tables=("customers", "Orders"))


def test_allowed_tables_list_and_describe(restricted: Settings) -> None:
    names = {t["name"] for t in ok(call_tool(restricted, "list_tables"))["tables"]}
    assert names == {"customers", "orders"}
    ok(call_tool(restricted, "describe_table", {"table": "orders"}))
    message = error_text(call_tool(restricted, "describe_table", {"table": "products"}))
    assert "not found" in message
    info = ok(call_tool(restricted, "get_database_info"))
    assert "customers" in info["allowed_tables"]


@pytest.mark.parametrize("sql", [
    "SELECT o.order_id, c.name FROM orders o JOIN customers c "
    "ON c.customer_id = o.customer_id",
    "SELECT * FROM main.orders",
    "SELECT * FROM \"orders\"",
    "SELECT * FROM [customers]",
    "WITH x AS (SELECT * FROM orders) SELECT * FROM x",
    "WITH x(id) AS (SELECT order_id FROM orders), y AS (SELECT * FROM x) SELECT * FROM y",
    "SELECT * FROM (SELECT order_id FROM orders) AS sub",
    "SELECT * FROM orders WHERE customer_id IN (SELECT customer_id FROM customers)",
    "SELECT o.*, c.* FROM orders o, customers c WHERE o.customer_id = c.customer_id",
    "SELECT strftime('%Y-%m', order_date) AS month, COUNT(*) FROM orders GROUP BY 1",
])
def test_allowed_tables_accepts(restricted: Settings, sql: str) -> None:
    ok(call_tool(restricted, "run_query", {"sql": sql}))


@pytest.mark.parametrize("sql", [
    "SELECT * FROM products",
    "SELECT * FROM PRODUCTS",
    "SELECT * FROM orders JOIN order_items ON order_items.order_id = orders.order_id",
    "SELECT * FROM orders o LEFT OUTER JOIN [order_items] i ON i.order_id = o.order_id",
    "SELECT * FROM orders, products",
    "SELECT * FROM customers c, orders o, \"products\" p",
    "SELECT * FROM orders WHERE order_id IN (SELECT order_id FROM order_items)",
    "SELECT (SELECT COUNT(*) FROM products) AS n",
    "SELECT * FROM (SELECT * FROM products) p",
    "SELECT * FROM v_order_summary",
    "SELECT * FROM sqlite_master",
    "SELECT * FROM main.products",
    "SELECT * FROM orders o JOIN customers c ON c.customer_id = o.customer_id, products",
    "WITH x AS (SELECT * FROM products) SELECT * FROM x",
    "SELECT * FROM pragma_table_info('products')",
    "SELECT * FROM (orders JOIN products ON 1 = 1)",
])
def test_allowed_tables_rejects(restricted: Settings, sql: str) -> None:
    message = error_text(call_tool(restricted, "run_query", {"sql": sql}))
    assert "Query rejected" in message


def test_allowed_tables_ignores_from_inside_functions() -> None:
    policy = TablePolicy(["orders"])
    for sql in (
        "SELECT EXTRACT(YEAR FROM order_date) FROM orders",
        "SELECT TRIM(LEADING '0' FROM status), SUBSTRING(status FROM 2 FOR 3) FROM orders",
        "SELECT * FROM orders WHERE status IS DISTINCT FROM 'cancelled'",
        "SELECT * FROM orders o WITH (NOLOCK) WHERE o.status = 'x'",
        "SELECT * FROM orders CROSS JOIN dual",
    ):
        family = "mssql" if "NOLOCK" in sql else "mysql"
        for tokens in prepare_query(sql, family)[1]:
            check_table_access(tokens, policy, "dbo", {"orders", "products"})


def test_allowed_tables_schema_qualified_entries() -> None:
    policy = TablePolicy(["dbo.orders", "sales.targets"])
    assert policy.allows(None, "orders", "dbo")
    assert policy.allows("dbo", "ORDERS", "dbo")
    assert policy.allows("sales", "targets", "dbo")
    assert not policy.allows(None, "targets", "dbo")
    assert not policy.allows("hr", "orders", "dbo")
    open_policy = TablePolicy([])
    assert open_policy.allows("any", "thing", None)


# ------------------------------------------------------------------------------------
# JSON conversion
# ------------------------------------------------------------------------------------


def test_json_conversion() -> None:
    uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    values = {
        "dec": Decimal("1234.50"),
        "dec_int": Decimal("42"),
        "dec_big": Decimal("12345678901234567.89"),
        "dec_nan": Decimal("NaN"),
        "date": date(2026, 10, 15),
        "datetime": datetime(2026, 10, 15, 13, 45, 30, 123000),
        "time": time(9, 30),
        "timedelta": timedelta(hours=26, minutes=5, seconds=7),
        "neg_timedelta": -timedelta(minutes=90),
        "bytes": b"\x00\xffAB",
        "bytearray": bytearray(b"\x01"),
        "memoryview": memoryview(b"\x02"),
        "big_bytes": b"\x00" * 300,
        "uuid": uid,
        "float_inf": float("inf"),
        "none": None,
        "bool": True,
        "nested": [Decimal("1.5"), {"d": date(2026, 1, 1)}],
    }
    out = to_json_safe(values)
    json.dumps(out, allow_nan=False)  # must be strictly JSON serialisable
    assert out["dec"] == 1234.5
    assert out["dec_int"] == 42 and isinstance(out["dec_int"], int)
    assert out["dec_big"] == "12345678901234567.89"
    assert out["dec_nan"] == "NaN"
    assert out["date"] == "2026-10-15"
    assert out["datetime"] == "2026-10-15T13:45:30.123000"
    assert out["time"] == "09:30:00"
    assert out["timedelta"] == "26:05:07"
    assert out["neg_timedelta"] == "-01:30:00"
    assert out["bytes"] == "0x00ff4142"
    assert out["bytearray"] == "0x01"
    assert out["memoryview"] == "0x02"
    assert out["big_bytes"].endswith("(300 bytes total)")
    assert out["uuid"] == str(uid)
    assert out["float_inf"] == "inf"
    assert out["none"] is None and out["bool"] is True
    assert out["nested"] == [1.5, {"d": "2026-01-01"}]


def test_query_results_are_json_safe(service: SqlService) -> None:
    result = service.run_query(
        "SELECT CAST(12.5 AS NUMERIC) AS n, X'DEADBEEF' AS blob, order_date "
        "FROM orders LIMIT 1"
    )
    json.dumps(result, allow_nan=False)
    assert result["rows"][0][1] == "0xdeadbeef"


# ------------------------------------------------------------------------------------
# Logging and configuration
# ------------------------------------------------------------------------------------


def test_query_log(settings: Settings) -> None:
    service = SqlService(settings)
    service.run_query("SELECT * FROM customers")
    with pytest.raises(Exception):
        service.run_query("SELECT nope FROM customers")
    with pytest.raises(Exception):
        service.run_query("DROP TABLE customers")
    lines = [json.loads(x) for x in
             settings.query_log_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3
    good, bad, rejected = lines
    assert good["status"] == "ok" and good["row_count"] == 30 and good["error"] is None
    assert good["sql"] == "SELECT * FROM customers"
    assert good["duration_ms"] >= 0 and good["timestamp"]
    assert bad["status"] == "error" and "no such column" in bad["error"]
    assert rejected["status"] == "error" and rejected["error"].startswith("rejected")


def test_password_never_exposed() -> None:
    settings = Settings(database_url="mysql+pymysql://reader:S3cret!pw@db.example:3306/sales")
    assert "S3cret" not in repr(settings)
    assert "S3cret" not in settings.safe_url
    assert "***" in settings.safe_url


def test_password_redacted_from_errors() -> None:
    settings = Settings(database_url="mysql+pymysql://reader:S3cretPw@127.0.0.1:1/sales")
    service = SqlService(settings)
    assert service.db.redact("failed for S3cretPw") == "failed for ***"


def test_settings_from_env() -> None:
    settings = Settings.from_env({
        "DATABASE_URL": "mssql+pyodbc://u:p@h:1433/erp?driver=ODBC+Driver+18+for+SQL+Server",
        "MAX_ROWS": "50",
        "QUERY_TIMEOUT_SECONDS": "5",
        "ALLOWED_TABLES": "orders, customers ,",
        "SERVER_NAME": "erp-mssql",
    })
    assert settings.max_rows == 50 and settings.query_timeout_seconds == 5
    assert settings.allowed_tables == ("orders", "customers")
    assert settings.server_name == "erp-mssql"
    defaults = Settings.from_env({"DATABASE_URL": "sqlite:///x.db"})
    assert (defaults.max_rows, defaults.query_timeout_seconds) == (500, 30)
    assert defaults.server_name == "sql-database"
    with pytest.raises(ConfigError):
        Settings.from_env({})
    with pytest.raises(ConfigError):
        Settings.from_env({"DATABASE_URL": "sqlite:///x.db", "MAX_ROWS": "lots"})
    with pytest.raises(ConfigError):
        Settings.from_env({"DATABASE_URL": "postgresql://u:p@h/db"})
    with pytest.raises(ConfigError) as exc:
        Settings.from_env({"DATABASE_URL": "not a url :secretpw@"})
    assert "secretpw" not in str(exc.value)


def test_connection_error_is_friendly(tmp_path: Path) -> None:
    settings = Settings(
        database_url="mysql+pymysql://reader:pw@127.0.0.1:1/sales",
        query_log_path=tmp_path / "q.log",
    )
    message = error_text(call_tool(settings, "get_database_info"))
    assert "Could not connect" in message
    assert "pw@" not in message


# ------------------------------------------------------------------------------------
# Oracle (no Oracle server needed: lexer, settings and session setup with fakes)
# ------------------------------------------------------------------------------------

ORACLE_URL = "oracle+oracledb://reader:S3cretPw@127.0.0.1:1/?service_name=ORCLPDB1"


@pytest.mark.parametrize("sql", [
    "SELECT * FROM orders ORDER BY order_date DESC FETCH FIRST 10 ROWS ONLY",
    "SELECT SYSDATE, SYSTIMESTAMP FROM DUAL",
    "SELECT q'[it's -- not a comment; DELETE]' AS s FROM dual",
    "SELECT Q'{a}' || nq'!b'!' || q'<c>' || q'(d)' FROM dual",
    "SELECT \"Order\", \"UPDATE\" FROM \"APP\".\"ORDERS\" o",
    "SELECT DBMS_LOB.SUBSTR(notes, 4000, 1), DBMS_RANDOM.VALUE FROM orders",
    "SELECT * FROM v$session_count",
    "SELECT * FROM orders AS OF TIMESTAMP SYSTIMESTAMP - INTERVAL '1' HOUR",
    "SELECT TRUNC(order_date, 'MM'), COUNT(*) FROM orders GROUP BY TRUNC(order_date, 'MM')",
    "SELECT * FROM (SELECT * FROM orders ORDER BY total_amount DESC) WHERE ROWNUM <= 5",
    "SELECT employee_id FROM emp START WITH manager_id IS NULL "
    "CONNECT BY PRIOR employee_id = manager_id",
    "SELECT 1 FROM dual;",
])
def test_oracle_read_queries_are_allowed(sql: str) -> None:
    prepare_query(sql, "oracle")


@pytest.mark.parametrize("sql", [
    # q-quote literals must not hide code, and must be well formed
    "SELECT q'[ ' ]' FROM dual; DELETE FROM orders",
    "SELECT q'[abc' FROM dual",
    "SELECT q' x ' FROM dual",
    # in Oracle [ and ` do not quote anything, so they must not mask code
    "SELECT [x; DELETE FROM orders] FROM dual",
    "SELECT `x; DELETE FROM orders` FROM dual",
    # database links
    "SELECT * FROM orders@remote_db",
    "SELECT * FROM \"ORDERS\"@\"REMOTE\"",
    # risky built-in packages and PL/SQL
    "SELECT DBMS_XMLGEN.GETXML('SELECT * FROM salaries') FROM dual",
    "SELECT SYS.DBMS_PIPE.RECEIVE_MESSAGE('x', 10) FROM dual",
    "SELECT \"DBMS_XMLGEN\".GETXML('x') FROM dual",
    "SELECT UTL_HTTP.REQUEST('http://evil.example') FROM dual",
    "SELECT UTL_INADDR.GET_HOST_ADDRESS('x') FROM dual",
    "SELECT HTTPURITYPE('http://evil.example').GETCLOB() FROM dual",
    "WITH FUNCTION f RETURN NUMBER IS BEGIN DELETE FROM orders; RETURN 1; END; "
    "SELECT f FROM dual",
    "DECLARE x NUMBER; BEGIN NULL; END;",
    "SELECT * FROM orders FOR UPDATE NOWAIT",
    "SELECT * FROM orders FOR UPDATE SKIP LOCKED",
])
def test_oracle_unsafe_queries_are_rejected(sql: str) -> None:
    with pytest.raises(UnsafeQueryError):
        prepare_query(sql, "oracle")


def test_oracle_wrong_dialect_hints() -> None:
    def hint(sql: str) -> str:
        return wrong_dialect_hint(tokenize(sql, "oracle"), "oracle")

    assert "FETCH FIRST" in hint("SELECT * FROM orders LIMIT 5")
    assert "FETCH FIRST" in hint("SELECT TOP 5 * FROM orders")
    assert "SYSDATE" in hint("SELECT GETDATE() FROM dual")
    assert "NVL" in hint("SELECT IFNULL(a, 0) FROM t")
    assert hint("SELECT * FROM orders FETCH FIRST 5 ROWS ONLY") == ""


def test_oracle_settings() -> None:
    settings = Settings.from_env({
        "DATABASE_URL": ORACLE_URL,
        "ORACLE_SCHEMA": "app_owner",
        "ORACLE_THICK_MODE": "yes",
        "ORACLE_CLIENT_LIB_DIR": r"C:\oracle\instantclient_23_6",
    })
    assert settings.url.get_backend_name() == "oracle"
    assert settings.oracle_schema == "app_owner"
    assert settings.oracle_thick_mode is True
    assert settings.oracle_client_lib_dir == r"C:\oracle\instantclient_23_6"
    assert "S3cretPw" not in settings.safe_url and "S3cretPw" not in repr(settings)
    defaults = Settings.from_env({"DATABASE_URL": ORACLE_URL})
    assert defaults.oracle_schema is None and defaults.oracle_thick_mode is False
    # plain oracle:// is pinned to python-oracledb
    plain = Settings(database_url="oracle://u:p@h:1521/?service_name=x")
    assert plain.url.drivername == "oracle+oracledb"
    for bad in ("app; DROP USER x", "1abc", "app owner", '"App"'):
        with pytest.raises(ConfigError, match="ORACLE_SCHEMA"):
            Settings(database_url=ORACLE_URL, oracle_schema=bad)


def test_oracle_engine_options(monkeypatch: pytest.MonkeyPatch) -> None:
    import server

    seen: list[dict[str, Any]] = []
    real = server.sa.create_engine

    def spy(url: Any, **kwargs: Any) -> Any:
        seen.append(dict(kwargs))
        kwargs.pop("thick_mode", None)  # don't really load Instant Client
        return real(url, **kwargs)

    monkeypatch.setattr(server.sa, "create_engine", spy)
    db = server.Database(Settings(database_url=ORACLE_URL))
    assert db.family == "oracle"
    assert seen[-1]["connect_args"] == {"tcp_connect_timeout": 15}
    assert "thick_mode" not in seen[-1]
    server.Database(Settings(database_url=ORACLE_URL, oracle_thick_mode=True))
    assert seen[-1]["thick_mode"] is True
    server.Database(Settings(database_url=ORACLE_URL, oracle_thick_mode=True,
                             oracle_client_lib_dir="/opt/ic"))
    assert seen[-1]["thick_mode"] == {"lib_dir": "/opt/ic"}


class _FakeCursor:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def execute(self, sql: str) -> None:
        self.log.append(sql)

    def close(self) -> None:
        pass


class _FakeDbapiConn:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.call_timeout = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.log)


class _FakeConnection:
    """Just enough of sqlalchemy.engine.Connection for the session-setup helpers."""

    def __init__(self) -> None:
        self.dbapi = _FakeDbapiConn()
        self.connection = type("Fairy", (), {"dbapi_connection": self.dbapi})()
        self.dialect = None
        self.rolled_back = False

    def exec_driver_sql(self, sql: str) -> None:
        self.dbapi.log.append(sql)

    def rollback(self) -> None:
        self.rolled_back = True


def test_oracle_thick_mode_without_client_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server

    def no_client(url: Any, **kwargs: Any) -> Any:
        raise RuntimeError("DPI-1047: Cannot locate a 64-bit Oracle Client library")

    monkeypatch.setattr(server.sa, "create_engine", no_client)
    with pytest.raises(ConfigError, match="ORACLE_CLIENT_LIB_DIR"):
        server.Database(Settings(database_url=ORACLE_URL, oracle_thick_mode=True))


def test_oracle_session_setup() -> None:
    from server import Database

    db = Database(Settings(database_url=ORACLE_URL, query_timeout_seconds=7,
                           oracle_schema="app_owner"))
    raw = _FakeDbapiConn()
    db._on_connect(raw, None)
    assert raw.log == ["ALTER SESSION SET CURRENT_SCHEMA = app_owner"]

    conn = _FakeConnection()
    db._begin_read_only(conn)  # type: ignore[arg-type]
    db._apply_timeout(conn)  # type: ignore[arg-type]
    assert conn.dbapi.log == ["SET TRANSACTION READ ONLY"]
    assert conn.dbapi.call_timeout == 7000
    db._clear_timeout(conn)  # type: ignore[arg-type]
    assert conn.dbapi.call_timeout == 0

    no_schema = Database(Settings(database_url=ORACLE_URL))
    raw = _FakeDbapiConn()
    no_schema._on_connect(raw, None)
    assert raw.log == []


def test_oracle_error_messages() -> None:
    from server import Database, _driver_hint

    db = Database(Settings(database_url=ORACLE_URL, query_timeout_seconds=9))
    timeout = db.describe_error(Exception("DPY-4024: call timeout of 9000 ms exceeded"))
    assert "9s time limit" in timeout
    assert "ORA-00942" in db.describe_error(
        Exception("ORA-00942: table or view does not exist"))
    assert "password" in _driver_hint("ORA-01017: invalid username/password")
    assert "service_name" in _driver_hint("ORA-12514: listener does not know of service")
    assert "ORACLE_THICK_MODE" in _driver_hint(
        "DPY-3010: connections to this database server version are not supported")
    assert "ORACLE_SCHEMA" in _driver_hint("ORA-01435: user does not exist")


def test_oracle_connection_error_is_friendly(tmp_path: Path) -> None:
    settings = Settings(database_url=ORACLE_URL, query_log_path=tmp_path / "q.log")
    message = error_text(call_tool(settings, "get_database_info"))
    assert "Could not connect" in message
    assert "S3cretPw" not in message


# ------------------------------------------------------------------------------------
# End to end over stdio
# ------------------------------------------------------------------------------------


def test_stdio_server_lists_tools(sample_db: Path, tmp_path: Path) -> None:
    """Launch `python server.py` as a subprocess and talk MCP over stdin/stdout."""
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env={
            "DATABASE_URL": f"sqlite:///{sample_db.as_posix()}",
            "QUERY_LOG_PATH": str(tmp_path / "stdio.log"),
            "SERVER_NAME": "stdio-test",
        },
        cwd=str(tmp_path),
    )

    async def go() -> tuple[set[str], Any]:
        async with Client(params) as client:
            tools = await client.list_tools()
            result = await client.call_tool("run_query", {"sql": TOP_CUSTOMERS_SQL})
            return {t.name for t in tools.tools}, result

    names, result = anyio.run(go)
    assert names == EXPECTED_TOOLS
    assert ok(result)["row_count"] == 10
