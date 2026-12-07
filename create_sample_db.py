"""Build sample_sales.db, a small SQLite sales database for local testing.

Tables: customers, products, orders (with a status column that includes
'cancelled'), and order_items. Orders span September-November 2026, with
October 2026 the busiest month.

The data is generated from a fixed random seed, so every run produces the
same database. Run:  python create_sample_db.py
"""

from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

DB_PATH = Path(__file__).with_name("sample_sales.db")
SEED = 20261001

CUSTOMERS = [
    ("Acme Corporation", "orders@acme.example", "United States", "New York"),
    ("Globex Industries", "buying@globex.example", "United States", "Springfield"),
    ("Initech Ltd", "procurement@initech.example", "United States", "Austin"),
    ("Umbrella Retail", "purchasing@umbrella.example", "United Kingdom", "London"),
    ("Stark Supplies", "supply@stark.example", "United States", "Los Angeles"),
    ("Wayne Hardware", "store@wayne.example", "United States", "Chicago"),
    ("Hooli Office", "office@hooli.example", "United States", "Palo Alto"),
    ("Vandelay Imports", "art@vandelay.example", "United States", "New York"),
    ("Soylent Foods", "kitchen@soylent.example", "Canada", "Toronto"),
    ("Tyrell Systems", "it@tyrell.example", "United States", "Seattle"),
    ("Wonka Confections", "sweets@wonka.example", "United Kingdom", "Manchester"),
    ("Cyberdyne Labs", "lab@cyberdyne.example", "United States", "Sunnyvale"),
    ("Oceanic Travel", "desk@oceanic.example", "Australia", "Sydney"),
    ("Pied Piper", "hello@piedpiper.example", "United States", "Palo Alto"),
    ("Dunder Paper Co", "sales@dunder.example", "United States", "Scranton"),
    ("Massive Dynamic", "ops@massive.example", "United States", "Boston"),
    ("Aperture Science", "test@aperture.example", "United States", "Cleveland"),
    ("Black Mesa Research", "admin@blackmesa.example", "United States", "Albuquerque"),
    ("Gringotts Finance", "vault@gringotts.example", "United Kingdom", "London"),
    ("Nakatomi Trading", "trade@nakatomi.example", "Japan", "Tokyo"),
    ("Monsters Inc", "energy@monsters.example", "United States", "Monstropolis"),
    ("Bluth Company", "family@bluth.example", "United States", "Newport Beach"),
    ("Sterling Cooper", "accounts@sterling.example", "United States", "New York"),
    ("Prestige Worldwide", "boats@prestige.example", "United States", "Los Angeles"),
    ("Kruger Industrial", "plant@kruger.example", "Germany", "Berlin"),
    ("Zenith Medical", "clinic@zenith.example", "Canada", "Vancouver"),
    ("Orion Logistics", "fleet@orion.example", "Netherlands", "Rotterdam"),
    ("Helios Energy", "power@helios.example", "Spain", "Madrid"),
    ("Northwind Traders", "orders@northwind.example", "United States", "Portland"),
    ("Contoso Pharma", "rx@contoso.example", "United States", "Redmond"),
]

PRODUCTS = [
    ("LAP-001", "Laptop Pro 14", "Computers", "1299.00"),
    ("LAP-002", "Laptop Air 13", "Computers", "999.00"),
    ("DSK-001", "Desktop Workstation", "Computers", "1849.00"),
    ("MON-001", "27in 4K Monitor", "Displays", "429.00"),
    ("MON-002", "24in FHD Monitor", "Displays", "179.00"),
    ("KEY-001", "Mechanical Keyboard", "Accessories", "119.00"),
    ("MOU-001", "Wireless Mouse", "Accessories", "39.99"),
    ("HDS-001", "Noise Cancelling Headset", "Audio", "249.00"),
    ("SPK-001", "Conference Speaker", "Audio", "189.50"),
    ("CAM-001", "4K Webcam", "Video", "149.00"),
    ("DOC-001", "USB-C Dock", "Accessories", "219.00"),
    ("CHR-001", "Ergonomic Office Chair", "Furniture", "549.00"),
    ("DSK-100", "Standing Desk", "Furniture", "699.00"),
    ("PRN-001", "Laser Printer", "Printers", "329.00"),
    ("INK-001", "Toner Cartridge", "Supplies", "89.95"),
    ("PAP-001", "Copy Paper (Box)", "Supplies", "42.50"),
    ("SSD-001", "1TB External SSD", "Storage", "129.00"),
    ("NAS-001", "4-Bay NAS", "Storage", "649.00"),
    ("RTR-001", "Wi-Fi 7 Router", "Networking", "279.00"),
    ("SWT-001", "24-Port Switch", "Networking", "359.00"),
]

# How many orders to place in each month, and the share of each status.
ORDERS_PER_MONTH = {(2026, 9): 70, (2026, 10): 160, (2026, 11): 90}
STATUSES = ["completed"] * 70 + ["shipped"] * 12 + ["pending"] * 6 + ["cancelled"] * 12

SCHEMA = """
DROP TABLE IF EXISTS order_items;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS products;
DROP TABLE IF EXISTS customers;

CREATE TABLE customers (
    customer_id   INTEGER PRIMARY KEY,
    name          TEXT    NOT NULL,
    email         TEXT    NOT NULL UNIQUE,
    country       TEXT    NOT NULL,
    city          TEXT,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT
);

CREATE TABLE products (
    product_id    INTEGER PRIMARY KEY,
    sku           TEXT    NOT NULL UNIQUE,
    name          TEXT    NOT NULL,
    category      TEXT    NOT NULL,
    unit_price    NUMERIC(10, 2) NOT NULL,
    created_by    TEXT
);

CREATE TABLE orders (
    order_id      INTEGER PRIMARY KEY,
    customer_id   INTEGER NOT NULL REFERENCES customers(customer_id),
    order_date    TEXT    NOT NULL,
    status        TEXT    NOT NULL
                  CHECK (status IN ('pending', 'shipped', 'completed', 'cancelled')),
    total_amount  NUMERIC(12, 2) NOT NULL,
    updated_at    TEXT
);

CREATE TABLE order_items (
    order_item_id INTEGER PRIMARY KEY,
    order_id      INTEGER NOT NULL REFERENCES orders(order_id),
    product_id    INTEGER NOT NULL REFERENCES products(product_id),
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    unit_price    NUMERIC(10, 2) NOT NULL,
    line_total    NUMERIC(12, 2) NOT NULL
);

CREATE INDEX idx_orders_date ON orders(order_date);
CREATE INDEX idx_orders_customer ON orders(customer_id);
CREATE INDEX idx_items_order ON order_items(order_id);

CREATE VIEW v_order_summary AS
SELECT o.order_id, o.order_date, o.status, o.total_amount,
       c.customer_id, c.name AS customer_name
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id;
"""


def _money(value: Decimal) -> Decimal:
    """Round a Decimal to cents."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _random_datetime(rng: random.Random, year: int, month: int) -> datetime:
    """Pick a random business-hours timestamp within the given month."""
    start = datetime(year, month, 1)
    end = datetime(year + (month == 12), month % 12 + 1, 1)
    days = (end - start).days
    return start + timedelta(
        days=rng.randrange(days),
        hours=rng.randint(8, 19),
        minutes=rng.randrange(60),
        seconds=rng.randrange(60),
    )


def build(db_path: Path = DB_PATH) -> Path:
    """Create (or recreate) the sample database at db_path and return the path."""
    rng = random.Random(SEED)
    Path(db_path).unlink(missing_ok=True)  # start fresh, so it can be run again
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)

        for cid, (name, email, country, city) in enumerate(CUSTOMERS, start=1):
            created = datetime(2025, 1, 1) + timedelta(days=rng.randrange(500))
            conn.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, name, email, country, city, created.isoformat(sep=" "), None),
            )

        for pid, (sku, name, category, price) in enumerate(PRODUCTS, start=1):
            conn.execute(
                "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)",
                (pid, sku, name, category, price, "catalog-import"),
            )

        # Bigger customers order more often: weight customers unevenly.
        weights = [rng.uniform(0.3, 3.0) for _ in CUSTOMERS]
        customer_ids = list(range(1, len(CUSTOMERS) + 1))

        placed: list[tuple[datetime, int]] = []
        for (year, month), count in ORDERS_PER_MONTH.items():
            for _ in range(count):
                cust = rng.choices(customer_ids, weights=weights)[0]
                placed.append((_random_datetime(rng, year, month), cust))
        placed.sort()

        item_id = 1
        for order_id, (when, cust) in enumerate(placed, start=1):
            status = rng.choice(STATUSES)
            lines = []
            for pid in rng.sample(range(1, len(PRODUCTS) + 1), k=rng.randint(1, 4)):
                qty = rng.randint(1, 6)
                price = Decimal(PRODUCTS[pid - 1][3])
                lines.append((pid, qty, price, _money(price * qty)))
            total = _money(sum((line[3] for line in lines), Decimal("0")))

            updated = when + timedelta(days=rng.randint(0, 5)) if status != "pending" else None
            conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    cust,
                    when.isoformat(sep=" "),
                    status,
                    str(total),
                    updated.isoformat(sep=" ") if updated else None,
                ),
            )
            for pid, qty, price, line_total in lines:
                conn.execute(
                    "INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?)",
                    (item_id, order_id, pid, qty, str(price), str(line_total)),
                )
                item_id += 1

        conn.commit()
    finally:
        conn.close()
    return db_path


if __name__ == "__main__":
    path = build()
    with sqlite3.connect(path) as check:
        counts = {
            t: check.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("customers", "products", "orders", "order_items")
        }
        october = check.execute(
            "SELECT COUNT(*) FROM orders WHERE order_date >= '2026-10-01' "
            "AND order_date < '2026-11-01'"
        ).fetchone()[0]
        cancelled = check.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'cancelled'"
        ).fetchone()[0]
    print(f"Created {path}")
    print(", ".join(f"{t}: {n}" for t, n in counts.items()))
    print(f"October 2026 orders: {october}; cancelled orders overall: {cancelled}")
