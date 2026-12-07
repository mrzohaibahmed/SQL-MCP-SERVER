"""Prepare a real MySQL / MariaDB / SQL Server instance for the integration tests.

What it does, on the server given by an *admin* URL:
1. (Re)creates a database called `mcp_test` (only that database is touched).
2. Loads the sample data from sample_sales.db (customers, products, orders,
   order_items, the v_order_summary view) with real DECIMAL / DATETIME types,
   plus a `type_samples` table with tricky column types for JSON conversion.
3. Creates a read-only user `mcp_test_ro` with a random password
   (MySQL/MariaDB: GRANT SELECT; SQL Server: LOGIN + USER + db_datareader).
4. Writes TEST_<NAME>_URL (read-only) and TEST_<NAME>_ADMIN_URL to
   tests/integration.env (git-ignored), which tests/test_integration.py reads.

Usage:
    python tests/setup_integration_dbs.py mysql   "mysql+pymysql://root@127.0.0.1:3307/"
    python tests/setup_integration_dbs.py mariadb "mariadb+pymysql://root@127.0.0.1:3308/"
    python tests/setup_integration_dbs.py mssql   "mssql+pyodbc://@localhost\\SQLEXPRESS/master?driver=ODBC+Driver+18+for+SQL+Server&trusted_connection=yes&TrustServerCertificate=yes"
"""

from __future__ import annotations

import secrets
import sqlite3
import sys
import uuid
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DB = ROOT / "sample_sales.db"
ENV_FILE = Path(__file__).with_name("integration.env")
TEST_DB = "mcp_test"
RO_USER = "mcp_test_ro"

metadata = sa.MetaData()
customers = sa.Table(
    "customers", metadata,
    sa.Column("customer_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("email", sa.String(150), nullable=False, unique=True),
    sa.Column("country", sa.String(60), nullable=False),
    sa.Column("city", sa.String(60)),
    sa.Column("created_at", sa.DateTime, nullable=False),
    sa.Column("updated_at", sa.DateTime),
)
products = sa.Table(
    "products", metadata,
    sa.Column("product_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("sku", sa.String(20), nullable=False, unique=True),
    sa.Column("name", sa.String(100), nullable=False),
    sa.Column("category", sa.String(50), nullable=False),
    sa.Column("unit_price", sa.Numeric(10, 2), nullable=False),
    sa.Column("created_by", sa.String(50)),
)
orders = sa.Table(
    "orders", metadata,
    sa.Column("order_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("customer_id", sa.Integer, sa.ForeignKey("customers.customer_id"),
              nullable=False),
    sa.Column("order_date", sa.DateTime, nullable=False, index=True),
    sa.Column("status", sa.String(20), nullable=False),
    sa.Column("total_amount", sa.Numeric(12, 2), nullable=False),
    sa.Column("updated_at", sa.DateTime),
)
order_items = sa.Table(
    "order_items", metadata,
    sa.Column("order_item_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("order_id", sa.Integer, sa.ForeignKey("orders.order_id"), nullable=False),
    sa.Column("product_id", sa.Integer, sa.ForeignKey("products.product_id"),
              nullable=False),
    sa.Column("quantity", sa.Integer, nullable=False),
    sa.Column("unit_price", sa.Numeric(10, 2), nullable=False),
    sa.Column("line_total", sa.Numeric(12, 2), nullable=False),
)
type_samples = sa.Table(
    "type_samples", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("amount", sa.Numeric(12, 2)),
    sa.Column("big_amount", sa.Numeric(30, 10)),
    sa.Column("ratio", sa.Float),
    sa.Column("happened_on", sa.Date),
    sa.Column("happened_at", sa.DateTime),
    sa.Column("start_time", sa.Time),
    sa.Column("guid", sa.Uuid),
    sa.Column("payload", sa.LargeBinary(16)),
    sa.Column("note", sa.Unicode(50)),
)

TYPE_SAMPLE_ROW = {
    "id": 1,
    "amount": Decimal("1234.50"),
    "big_amount": Decimal("12345678901234567890.1234567890"),
    "ratio": 0.25,
    "happened_on": date(2026, 10, 15),
    "happened_at": datetime(2026, 10, 15, 13, 45, 30),
    "start_time": time(9, 30),
    "guid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
    "payload": b"\xde\xad\xbe\xef",
    "note": "Café ☕ naïve",
}

VIEW_SQL = """
CREATE VIEW v_order_summary AS
SELECT o.order_id, o.order_date, o.status, o.total_amount,
       c.customer_id, c.name AS customer_name
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
"""


def _sample_rows() -> dict[str, list[dict]]:
    """Read sample_sales.db and convert text dates / numerics to Python types."""
    if not SAMPLE_DB.exists():
        sys.exit("sample_sales.db not found: run python create_sample_db.py first")

    def dt(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None

    with sqlite3.connect(SAMPLE_DB) as conn:
        conn.row_factory = sqlite3.Row
        q = lambda sql: [dict(r) for r in conn.execute(sql)]  # noqa: E731
        data = {
            "customers": q("SELECT * FROM customers ORDER BY customer_id"),
            "products": q("SELECT product_id, sku, name, category, "
                          "CAST(unit_price AS TEXT) AS unit_price, created_by "
                          "FROM products ORDER BY product_id"),
            "orders": q("SELECT order_id, customer_id, order_date, status, "
                        "CAST(total_amount AS TEXT) AS total_amount, updated_at "
                        "FROM orders ORDER BY order_id"),
            "order_items": q("SELECT order_item_id, order_id, product_id, quantity, "
                             "CAST(unit_price AS TEXT) AS unit_price, "
                             "CAST(line_total AS TEXT) AS line_total "
                             "FROM order_items ORDER BY order_item_id"),
        }
    for row in data["customers"]:
        row["created_at"], row["updated_at"] = dt(row["created_at"]), dt(row["updated_at"])
    for row in data["products"]:
        row["unit_price"] = Decimal(row["unit_price"])
    for row in data["orders"]:
        row["order_date"], row["updated_at"] = dt(row["order_date"]), dt(row["updated_at"])
        row["total_amount"] = Decimal(row["total_amount"])
    for row in data["order_items"]:
        row["unit_price"] = Decimal(row["unit_price"])
        row["line_total"] = Decimal(row["line_total"])
    return data


def _random_password() -> str:
    # Upper, lower, digit and symbol for SQL Server's password policy; URL-safe chars only.
    return "Ro-" + secrets.token_urlsafe(18).replace("-", "x").replace("_", "y") + "-9aZ"


def _create_database(admin: URL) -> URL:
    """Drop and recreate mcp_test; return the admin URL pointing at it."""
    backend = admin.get_backend_name()
    engine = sa.create_engine(admin, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        if backend == "mssql":
            conn.exec_driver_sql(
                f"IF DB_ID('{TEST_DB}') IS NOT NULL BEGIN "
                f"ALTER DATABASE [{TEST_DB}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                f"DROP DATABASE [{TEST_DB}]; END"
            )
            conn.exec_driver_sql(f"CREATE DATABASE [{TEST_DB}]")
        else:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
            conn.exec_driver_sql(
                f"CREATE DATABASE `{TEST_DB}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    engine.dispose()
    return admin.set(database=TEST_DB)


def _load_data(admin_db: URL) -> None:
    engine = sa.create_engine(admin_db)
    data = _sample_rows()
    with engine.begin() as conn:
        metadata.create_all(conn)
        for table in (customers, products, orders, order_items):
            conn.execute(table.insert(), data[table.name])
        conn.execute(type_samples.insert(), [TYPE_SAMPLE_ROW])
        conn.exec_driver_sql(VIEW_SQL)
    if admin_db.get_backend_name() in ("mysql", "mariadb"):
        with engine.connect() as conn:  # refresh TABLE_ROWS statistics
            for table in ("customers", "products", "orders", "order_items"):
                conn.exec_driver_sql(f"ANALYZE TABLE `{table}`").fetchall()
    engine.dispose()


def _run(conn: sa.Connection, sql: str) -> None:
    """Execute SQL verbatim (no driver-side %-formatting, so '%' hosts work)."""
    conn.exec_driver_sql(sql, execution_options={"no_parameters": True})


def _create_read_only_user(admin: URL, password: str) -> None:
    backend = admin.get_backend_name()
    engine = sa.create_engine(admin.set(database=TEST_DB), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        if backend == "mssql":
            _run(conn, 
                f"IF SUSER_ID('{RO_USER}') IS NOT NULL DROP LOGIN [{RO_USER}]"
            )
            _run(conn, 
                f"CREATE LOGIN [{RO_USER}] WITH PASSWORD = '{password}', "
                f"DEFAULT_DATABASE = [{TEST_DB}], CHECK_POLICY = ON"
            )
            _run(conn, f"CREATE USER [{RO_USER}] FOR LOGIN [{RO_USER}]")
            _run(conn, f"ALTER ROLE db_datareader ADD MEMBER [{RO_USER}]")
        else:
            _run(conn, f"DROP USER IF EXISTS '{RO_USER}'@'%'")
            _run(conn, f"CREATE USER '{RO_USER}'@'%' IDENTIFIED BY '{password}'")
            _run(conn, f"GRANT SELECT, SHOW VIEW ON `{TEST_DB}`.* TO '{RO_USER}'@'%'")
    engine.dispose()


def _read_only_url(admin: URL, password: str) -> URL:
    url = admin.set(username=RO_USER, password=password, database=TEST_DB)
    if admin.get_backend_name() == "mssql":
        query = {k: v for k, v in admin.query.items()
                 if k.lower() not in ("trusted_connection",)}
        url = url.set(query=query)
    return url


def _write_env(name: str, ro_url: URL, admin_db: URL) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else [
        "# Written by tests/setup_integration_dbs.py. Local test credentials: do not commit."
    ]
    keys = {f"TEST_{name.upper()}_URL": ro_url, f"TEST_{name.upper()}_ADMIN_URL": admin_db}
    lines = [ln for ln in lines if ln.split("=", 1)[0] not in keys]
    lines += [f"{k}={v.render_as_string(hide_password=False)}" for k, v in keys.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in ("mysql", "mariadb", "mssql"):
        sys.exit(__doc__)
    name, admin = sys.argv[1], make_url(sys.argv[2])
    password = _random_password()
    admin_db = _create_database(admin)
    _load_data(admin_db)
    _create_read_only_user(admin, password)
    ro_url = _read_only_url(admin, password)

    check = sa.create_engine(ro_url)
    with check.connect() as conn:
        n = conn.exec_driver_sql("SELECT COUNT(*) FROM orders").scalar()
    check.dispose()
    _write_env(name, ro_url, admin_db)
    print(f"{name}: database {TEST_DB} ready ({n} orders); read-only user {RO_USER}; "
          f"URLs written to {ENV_FILE.name}")


if __name__ == "__main__":
    main()
