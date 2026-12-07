"""Create a demo customer database (customers, orders, support tickets) on MySQL/MariaDB.

    python create_customer_db.py                                   # local test MySQL on 3307
    python create_customer_db.py "mysql+pymysql://root:pw@127.0.0.1:3306/"
    python create_customer_db.py --no-env                          # don't touch .env

What it does, using an *admin* connection URL:
  1. Drops and recreates the database `customer_demo` (utf8mb4).
  2. Creates 8 tables and 2 views, filled with realistic, repeatable sample data
     (fixed random seed: every run produces the same rows).
  3. Creates the read-only user `customer_ro` (SELECT and SHOW VIEW only) with a new
     random password.
  4. Sets DATABASE_URL in .env to that read-only user (the previous DATABASE_URL line
     is kept as a comment) and BUSINESS_NOTES_PATH to business_notes_customer.md.

The admin password is never printed or stored. The read-only password goes only into .env.
"""

from __future__ import annotations

import argparse
import random
import re
import secrets
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
DB_NAME = "customer_demo"
RO_USER = "customer_ro"
NOTES_FILE = "business_notes_customer.md"
DEFAULT_ADMIN_URL = "mysql+pymysql://root@127.0.0.1:3307/"
SEED = 20261204
TODAY = date(2026, 12, 1)  # data runs from 2025-01-01 up to the end of November 2026

# ------------------------------------------------------------------------------- schema

SCHEMA = [
    """CREATE TABLE regions (
        region_id   INT PRIMARY KEY,
        name        VARCHAR(50) NOT NULL,
        country     VARCHAR(50) NOT NULL
    ) COMMENT='Sales regions; every customer belongs to one'""",
    """CREATE TABLE customers (
        customer_id   INT PRIMARY KEY,
        first_name    VARCHAR(50) NOT NULL,
        last_name     VARCHAR(50) NOT NULL,
        email         VARCHAR(120) NOT NULL UNIQUE,
        phone         VARCHAR(30),
        company       VARCHAR(100) COMMENT 'NULL for consumer customers',
        segment       ENUM('consumer','small_business','enterprise') NOT NULL,
        region_id     INT NOT NULL,
        city          VARCHAR(60) NOT NULL,
        status        ENUM('active','churned') NOT NULL DEFAULT 'active',
        signup_date   DATE NOT NULL,
        churned_date  DATE COMMENT 'Set only when status = churned',
        FOREIGN KEY (region_id) REFERENCES regions(region_id),
        INDEX ix_customers_segment (segment),
        INDEX ix_customers_signup (signup_date)
    ) COMMENT='One row per customer account'""",
    """CREATE TABLE products (
        product_id  INT PRIMARY KEY,
        sku         VARCHAR(20) NOT NULL UNIQUE,
        name        VARCHAR(100) NOT NULL,
        category    VARCHAR(40) NOT NULL,
        unit_price  DECIMAL(10,2) NOT NULL COMMENT 'Current list price in USD',
        is_active   BOOLEAN NOT NULL DEFAULT TRUE
    )""",
    """CREATE TABLE orders (
        order_id      INT PRIMARY KEY,
        customer_id   INT NOT NULL,
        order_date    DATETIME NOT NULL,
        status        ENUM('pending','paid','shipped','delivered','cancelled','refunded') NOT NULL,
        payment_method ENUM('card','bank_transfer','cash_on_delivery','wallet') NOT NULL,
        discount_amount DECIMAL(10,2) NOT NULL DEFAULT 0,
        total_amount  DECIMAL(12,2) NOT NULL COMMENT 'USD, after discount',
        FOREIGN KEY (customer_id) REFERENCES customers(customer_id),
        INDEX ix_orders_date (order_date),
        INDEX ix_orders_status (status)
    )""",
    """CREATE TABLE order_items (
        order_item_id INT PRIMARY KEY,
        order_id      INT NOT NULL,
        product_id    INT NOT NULL,
        quantity      INT NOT NULL,
        unit_price    DECIMAL(10,2) NOT NULL COMMENT 'Price charged at order time',
        FOREIGN KEY (order_id) REFERENCES orders(order_id),
        FOREIGN KEY (product_id) REFERENCES products(product_id)
    )""",
    """CREATE TABLE agents (
        agent_id   INT PRIMARY KEY,
        name       VARCHAR(80) NOT NULL,
        email      VARCHAR(120) NOT NULL UNIQUE,
        team       ENUM('billing','technical','general') NOT NULL,
        hired_date DATE NOT NULL,
        is_active  BOOLEAN NOT NULL DEFAULT TRUE
    ) COMMENT='Customer support agents'""",
    """CREATE TABLE tickets (
        ticket_id          INT PRIMARY KEY,
        customer_id        INT NOT NULL,
        order_id           INT COMMENT 'Set when the ticket is about a specific order',
        agent_id           INT COMMENT 'NULL while unassigned',
        subject            VARCHAR(150) NOT NULL,
        category           ENUM('billing','delivery','product_issue','account','refund','other') NOT NULL,
        priority           ENUM('low','medium','high','urgent') NOT NULL,
        status             ENUM('open','pending','resolved','closed') NOT NULL,
        channel            ENUM('email','phone','chat','web_form') NOT NULL,
        created_at         DATETIME NOT NULL,
        first_response_at  DATETIME COMMENT 'First agent reply; NULL if none yet',
        resolved_at        DATETIME COMMENT 'Set for resolved and closed tickets',
        satisfaction_score TINYINT COMMENT 'CSAT 1-5 from the post-resolution survey; NULL if not answered',
        FOREIGN KEY (customer_id) REFERENCES customers(customer_id),
        FOREIGN KEY (order_id) REFERENCES orders(order_id),
        FOREIGN KEY (agent_id) REFERENCES agents(agent_id),
        INDEX ix_tickets_created (created_at),
        INDEX ix_tickets_status (status)
    ) COMMENT='Customer support tickets'""",
    """CREATE TABLE ticket_messages (
        message_id  INT PRIMARY KEY,
        ticket_id   INT NOT NULL,
        sender      ENUM('customer','agent') NOT NULL,
        sent_at     DATETIME NOT NULL,
        body        TEXT NOT NULL,
        FOREIGN KEY (ticket_id) REFERENCES tickets(ticket_id)
    )""",
    """CREATE VIEW customer_summary AS
        SELECT c.customer_id,
               CONCAT(c.first_name, ' ', c.last_name) AS customer_name,
               c.segment, c.status, r.name AS region,
               COUNT(DISTINCT CASE WHEN o.status NOT IN ('cancelled','refunded') THEN o.order_id END) AS orders,
               COALESCE(SUM(CASE WHEN o.status NOT IN ('cancelled','refunded') THEN o.total_amount END), 0) AS lifetime_revenue,
               MAX(o.order_date) AS last_order_date
        FROM customers c
        JOIN regions r ON r.region_id = c.region_id
        LEFT JOIN orders o ON o.customer_id = c.customer_id
        GROUP BY c.customer_id, customer_name, c.segment, c.status, r.name""",
    """CREATE VIEW ticket_overview AS
        SELECT t.ticket_id, t.created_at, t.category, t.priority, t.status, t.channel,
               a.name AS agent, a.team,
               TIMESTAMPDIFF(MINUTE, t.created_at, t.first_response_at) / 60 AS first_response_hours,
               TIMESTAMPDIFF(MINUTE, t.created_at, t.resolved_at) / 60 AS resolution_hours,
               t.satisfaction_score
        FROM tickets t
        LEFT JOIN agents a ON a.agent_id = t.agent_id""",
]

# ---------------------------------------------------------------------------- sample data

FIRST = ["Ali", "Ayesha", "Hamza", "Fatima", "Usman", "Zainab", "Bilal", "Sara", "Omar",
         "Hira", "Ahmed", "Maryam", "Hassan", "Amna", "Imran", "Sana", "James", "Emma",
         "Oliver", "Sophia", "Liam", "Mia", "Noah", "Ava", "Yusuf", "Layla", "Khalid",
         "Noor", "Daniel", "Grace"]
LAST = ["Khan", "Ahmed", "Malik", "Hussain", "Sheikh", "Butt", "Qureshi", "Raza", "Iqbal",
        "Chaudhry", "Smith", "Brown", "Wilson", "Taylor", "Clark", "Al-Farsi", "Al-Mansoori",
        "Haddad", "Rahman", "Siddiqui"]
COMPANIES = ["Indus Traders", "Crescent Textiles", "Skyline Builders", "Bright Path Tech",
             "Al Noor Foods", "Harbor Logistics", "Green Valley Farms", "Summit Retail",
             "Falcon Electronics", "Blue Wave Media", "Pioneer Pharma", "Metro Motors",
             "Oasis Hospitality", "Northgate Consulting", "Silverline Fabrics"]
REGIONS = [
    (1, "Punjab", "Pakistan", ["Lahore", "Faisalabad", "Rawalpindi", "Multan"]),
    (2, "Sindh", "Pakistan", ["Karachi", "Hyderabad"]),
    (3, "Islamabad Capital", "Pakistan", ["Islamabad"]),
    (4, "Gulf", "United Arab Emirates", ["Dubai", "Abu Dhabi", "Sharjah"]),
    (5, "Saudi Arabia", "Saudi Arabia", ["Riyadh", "Jeddah"]),
    (6, "United Kingdom", "United Kingdom", ["London", "Manchester", "Birmingham"]),
    (7, "North America", "United States", ["New York", "Houston", "Chicago"]),
]
PRODUCTS = [  # sku, name, category, price
    ("LAP-001", "ProBook 14 Laptop", "Laptops", "899.00"),
    ("LAP-002", "ProBook 16 Laptop", "Laptops", "1249.00"),
    ("LAP-003", "AirLite 13 Ultrabook", "Laptops", "1099.00"),
    ("MON-001", "24\" FHD Monitor", "Monitors", "159.00"),
    ("MON-002", "27\" QHD Monitor", "Monitors", "289.00"),
    ("MON-003", "34\" Ultrawide Monitor", "Monitors", "449.00"),
    ("ACC-001", "Wireless Mouse", "Accessories", "24.99"),
    ("ACC-002", "Mechanical Keyboard", "Accessories", "79.00"),
    ("ACC-003", "USB-C Docking Station", "Accessories", "149.00"),
    ("ACC-004", "Laptop Backpack", "Accessories", "45.00"),
    ("ACC-005", "HD Webcam", "Accessories", "59.00"),
    ("AUD-001", "Noise-Cancelling Headphones", "Audio", "199.00"),
    ("AUD-002", "Bluetooth Speaker", "Audio", "69.00"),
    ("AUD-003", "USB Conference Speakerphone", "Audio", "129.00"),
    ("NET-001", "Wi-Fi 6 Router", "Networking", "139.00"),
    ("NET-002", "8-Port Gigabit Switch", "Networking", "39.00"),
    ("STO-001", "1TB Portable SSD", "Storage", "109.00"),
    ("STO-002", "4TB External HDD", "Storage", "99.00"),
    ("SW-001", "Office Suite (1-year licence)", "Software", "99.00"),
    ("SW-002", "Antivirus Pro (1-year licence)", "Software", "39.00"),
]
AGENTS = [
    (1, "Nadia Aslam", "billing", "2023-02-01"),
    (2, "Kamran Javed", "billing", "2024-06-15"),
    (3, "Rehan Mirza", "technical", "2022-09-01"),
    (4, "Saima Tariq", "technical", "2023-11-20"),
    (5, "Adeel Shah", "technical", "2025-03-10"),
    (6, "Lubna Farooq", "general", "2022-01-10"),
    (7, "Tom Hughes", "general", "2024-01-08"),
    (8, "Rabia Noor", "general", "2025-08-01"),
]
TICKET_TEMPLATES = {
    "billing": ["Charged twice for order #{o}", "Invoice needed for order #{o}",
                "Card payment failed", "Question about VAT on my invoice"],
    "delivery": ["Order #{o} has not arrived", "Wrong delivery address on order #{o}",
                 "Package damaged on arrival", "Tracking number not working"],
    "product_issue": ["Laptop does not power on", "Monitor has dead pixels",
                      "Headphones only work on one side", "Router keeps disconnecting",
                      "Software licence key not accepted"],
    "account": ["Cannot reset my password", "Please update my company name",
                "Two-factor code not received", "Close my account"],
    "refund": ["Refund for order #{o}", "Return request for order #{o}",
               "Refund not received yet"],
    "other": ["Do you ship to my city?", "Bulk pricing for 50 laptops",
              "Warranty question", "Feedback on your website"],
}
CUSTOMER_LINES = ["Hi, I need help with this please.", "This is the second time I'm asking.",
                  "Can you give me an update?", "Thanks, that worked.",
                  "Attached a photo of the problem.", "Please call me back."]
AGENT_LINES = ["Thanks for reaching out, I'm looking into this now.",
               "Could you share your order number and a photo?",
               "I've escalated this to our technical team.",
               "The refund has been processed; it takes 5-7 business days.",
               "A replacement has been dispatched.", "Glad that's sorted. Anything else?"]


def _dt(day: date, rng: random.Random) -> datetime:
    return datetime(day.year, day.month, day.day, rng.randint(8, 21), rng.randint(0, 59),
                    rng.randint(0, 59))


def build_rows() -> dict[str, list[dict]]:
    rng = random.Random(SEED)
    start = date(2025, 1, 1)
    span = (TODAY - start).days
    rows: dict[str, list[dict]] = {k: [] for k in (
        "regions", "customers", "products", "orders", "order_items", "agents", "tickets",
        "ticket_messages")}

    rows["regions"] = [{"region_id": r, "name": n, "country": c} for r, n, c, _ in REGIONS]
    city_by_region = {r: cities for r, _, _, cities in REGIONS}
    rows["products"] = [
        {"product_id": i, "sku": s, "name": n, "category": c, "unit_price": Decimal(p),
         "is_active": s != "AUD-003"}
        for i, (s, n, c, p) in enumerate(PRODUCTS, 1)]
    prices = {p["product_id"]: p["unit_price"] for p in rows["products"]}
    rows["agents"] = [
        {"agent_id": a, "name": n, "team": t, "hired_date": date.fromisoformat(h),
         "email": n.lower().replace(" ", ".") + "@support.example.com", "is_active": a != 2}
        for a, n, t, h in AGENTS]

    # customers
    emails: set[str] = set()
    for cid in range(1, 241):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        segment = rng.choices(["consumer", "small_business", "enterprise"], [60, 30, 10])[0]
        region = rng.choices([r[0] for r in REGIONS], [30, 22, 12, 14, 8, 8, 6])[0]
        signup = start + timedelta(days=int(rng.random() ** 1.3 * (span - 30)))
        email = f"{first}.{last}{cid}".lower().replace("-", "") + "@example.com"
        emails.add(email)
        churned = rng.random() < 0.12 and signup < TODAY - timedelta(days=120)
        rows["customers"].append({
            "customer_id": cid, "first_name": first, "last_name": last, "email": email,
            "phone": f"+{rng.randint(1, 99)} {rng.randint(300, 399)} {rng.randint(1000000, 9999999)}",
            "company": None if segment == "consumer" else rng.choice(COMPANIES),
            "segment": segment, "region_id": region,
            "city": rng.choice(city_by_region[region]),
            "status": "churned" if churned else "active", "signup_date": signup,
            "churned_date": signup + timedelta(days=rng.randint(90, (TODAY - signup).days - 1))
            if churned else None,
        })

    # orders and order items (enterprise customers order more, and bigger)
    oid = item_id = 0
    for c in rows["customers"]:
        end = c["churned_date"] or TODAY - timedelta(days=1)
        n_orders = {"consumer": rng.randint(0, 4), "small_business": rng.randint(1, 7),
                    "enterprise": rng.randint(3, 12)}[c["segment"]]
        for _ in range(n_orders):
            days = (end - c["signup_date"]).days
            if days <= 0:
                break
            oid += 1
            when = _dt(c["signup_date"] + timedelta(days=rng.randint(0, days)), rng)
            age = (TODAY - when.date()).days
            if age < 3:
                status = rng.choice(["pending", "paid"])
            elif age < 10:
                status = rng.choices(["paid", "shipped", "cancelled"], [30, 60, 10])[0]
            else:
                status = rng.choices(["delivered", "cancelled", "refunded"], [88, 7, 5])[0]
            subtotal = Decimal("0")
            for pid in rng.sample(list(prices), rng.choices([1, 2, 3, 4], [50, 30, 15, 5])[0]):
                item_id += 1
                qty = rng.randint(1, 3) if c["segment"] != "enterprise" else rng.randint(2, 15)
                rows["order_items"].append({"order_item_id": item_id, "order_id": oid,
                                            "product_id": pid, "quantity": qty,
                                            "unit_price": prices[pid]})
                subtotal += prices[pid] * qty
            discount = (subtotal * Decimal(rng.choice(["0.05", "0.10"]))).quantize(Decimal("0.01")) \
                if rng.random() < 0.2 else Decimal("0.00")
            rows["orders"].append({
                "order_id": oid, "customer_id": c["customer_id"], "order_date": when,
                "status": status,
                "payment_method": rng.choices(["card", "bank_transfer", "cash_on_delivery", "wallet"],
                                              [50, 20, 20, 10])[0],
                "discount_amount": discount, "total_amount": subtotal - discount})

    # tickets and messages
    orders_by_customer: dict[int, list[dict]] = {}
    for o in rows["orders"]:
        orders_by_customer.setdefault(o["customer_id"], []).append(o)
    team_for = {"billing": "billing", "refund": "billing", "product_issue": "technical",
                "account": "general", "delivery": "general", "other": "general"}
    agents_by_team: dict[str, list[dict]] = {}
    for a in rows["agents"]:
        agents_by_team.setdefault(a["team"], []).append(a)
    response_hours = {"urgent": (0.1, 2), "high": (0.5, 6), "medium": (1, 24), "low": (2, 48)}
    tid = mid = 0
    for _ in range(420):
        tid += 1
        c = rng.choice(rows["customers"])
        category = rng.choices(list(TICKET_TEMPLATES), [18, 22, 25, 12, 13, 10])[0]
        order = None
        if category in ("billing", "delivery", "refund", "product_issue") and orders_by_customer.get(c["customer_id"]):
            order = rng.choice(orders_by_customer[c["customer_id"]])
        if order:
            created = order["order_date"] + timedelta(days=rng.randint(1, 20), hours=rng.randint(0, 12))
        else:
            created = _dt(c["signup_date"] + timedelta(days=rng.randint(0, max((TODAY - c["signup_date"]).days - 1, 0))), rng)
        if created.date() >= TODAY:
            created = _dt(TODAY - timedelta(days=rng.randint(1, 5)), rng)
        age_days = (TODAY - created.date()).days
        priority = rng.choices(["low", "medium", "high", "urgent"], [25, 45, 22, 8])[0]
        if age_days < 4:
            status = rng.choices(["open", "pending", "resolved"], [50, 30, 20])[0]
        else:
            status = rng.choices(["resolved", "closed", "pending", "open"], [45, 45, 6, 4])[0]
        candidates = [a for a in agents_by_team[team_for[category]] if a["hired_date"] <= created.date()]
        agent = rng.choice(candidates) if candidates and not (status == "open" and rng.random() < 0.5) else None
        lo, hi = response_hours[priority]
        first_response = created + timedelta(hours=rng.uniform(lo, hi)) if agent else None
        resolved = None
        if status in ("resolved", "closed") and first_response:
            resolved = first_response + timedelta(hours=rng.uniform(1, 24 * {"urgent": 1, "high": 2, "medium": 4, "low": 7}[priority]))
        if resolved and resolved.date() >= TODAY:
            resolved = datetime.combine(TODAY - timedelta(days=1), datetime.min.time()) + timedelta(hours=17)
            if resolved < (first_response or created):
                resolved, status = None, "pending"
        csat = None
        if resolved and rng.random() < 0.65:
            slow = (resolved - created).total_seconds() / 3600 > 72
            csat = rng.choices([1, 2, 3, 4, 5], [15, 15, 25, 25, 20] if slow else [3, 5, 12, 35, 45])[0]
        subject = rng.choice(TICKET_TEMPLATES[category]).format(o=order["order_id"] if order else rng.randint(1, max(oid, 1)))
        rows["tickets"].append({
            "ticket_id": tid, "customer_id": c["customer_id"],
            "order_id": order["order_id"] if order else None,
            "agent_id": agent["agent_id"] if agent else None, "subject": subject,
            "category": category, "priority": priority, "status": status,
            "channel": rng.choices(["email", "phone", "chat", "web_form"], [35, 20, 30, 15])[0],
            "created_at": created, "first_response_at": first_response, "resolved_at": resolved,
            "satisfaction_score": csat})
        # conversation: customer opens, agent replies, then a few back-and-forths
        mid += 1
        rows["ticket_messages"].append({"message_id": mid, "ticket_id": tid, "sender": "customer",
                                        "sent_at": created, "body": subject + ". " + rng.choice(CUSTOMER_LINES)})
        t = first_response
        for turn in range(rng.randint(0, 4) if t else 0):
            mid += 1
            sender = "agent" if turn % 2 == 0 else "customer"
            rows["ticket_messages"].append({
                "message_id": mid, "ticket_id": tid, "sender": sender, "sent_at": t,
                "body": rng.choice(AGENT_LINES if sender == "agent" else CUSTOMER_LINES)})
            t = t + timedelta(hours=rng.uniform(0.5, 20))
            if resolved and t > resolved:
                break
    return rows


# --------------------------------------------------------------------------- database work

def _run(conn: sa.Connection, sql: str) -> None:
    """Execute SQL verbatim (no driver-side %-formatting, so '%' hosts work)."""
    conn.exec_driver_sql(sql, execution_options={"no_parameters": True})


def create_database(admin: URL, rows: dict[str, list[dict]]) -> None:
    engine = sa.create_engine(admin.set(database=None), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        _run(conn, f"DROP DATABASE IF EXISTS `{DB_NAME}`")
        _run(conn, f"CREATE DATABASE `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    engine.dispose()

    engine = sa.create_engine(admin.set(database=DB_NAME))
    meta = sa.MetaData()
    with engine.begin() as conn:
        for ddl in SCHEMA:
            _run(conn, ddl)
        meta.reflect(conn)
        for table in ("regions", "customers", "products", "agents", "orders", "order_items",
                      "tickets", "ticket_messages"):
            conn.execute(meta.tables[table].insert(), rows[table])
    with engine.connect() as conn:  # refresh row-count statistics used by list_tables
        for table in rows:
            conn.exec_driver_sql(f"ANALYZE TABLE `{table}`").fetchall()
    engine.dispose()


def create_read_only_user(admin: URL, password: str) -> None:
    engine = sa.create_engine(admin.set(database=None), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        _run(conn, f"DROP USER IF EXISTS '{RO_USER}'@'%'")
        _run(conn, f"CREATE USER '{RO_USER}'@'%' IDENTIFIED BY '{password}'")
        _run(conn, f"GRANT SELECT, SHOW VIEW ON `{DB_NAME}`.* TO '{RO_USER}'@'%'")
    engine.dispose()


def update_env(database_url: str) -> None:
    """Set DATABASE_URL and BUSINESS_NOTES_PATH in .env, keeping old DATABASE_URL lines as comments."""
    lines = ENV_FILE.read_text(encoding="utf-8-sig").splitlines() if ENV_FILE.exists() else []
    out: list[str] = []
    for line in lines:
        if re.match(r"\s*(export\s+)?DATABASE_URL\s*=", line):
            out.append("# Previous (cPanel) database, restore it when ready:")
            out.append("# " + line.strip())
        elif re.match(r"\s*(export\s+)?BUSINESS_NOTES_PATH\s*=", line):
            continue
        else:
            out.append(line)
    out = [f"DATABASE_URL={database_url}", f"BUSINESS_NOTES_PATH={NOTES_FILE}"] + out
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("admin_url", nargs="?", default=DEFAULT_ADMIN_URL,
                        help=f"admin connection URL (default {DEFAULT_ADMIN_URL})")
    parser.add_argument("--no-env", action="store_true", help="do not modify .env")
    args = parser.parse_args()
    admin = make_url(args.admin_url)
    if admin.get_backend_name() not in ("mysql", "mariadb"):
        print("Only MySQL and MariaDB admin URLs are supported.", file=sys.stderr)
        return 2

    rows = build_rows()
    create_database(admin, rows)
    password = "Ro" + secrets.token_urlsafe(18).replace("-", "x").replace("_", "y")
    create_read_only_user(admin, password)
    ro_url = admin.set(username=RO_USER, password=password, database=DB_NAME)

    print(f"Created database `{DB_NAME}` on {admin.host}:{admin.port or 3306}:")
    for table, data in rows.items():
        print(f"  {table:<16} {len(data):>5} rows")
    print("  views: customer_summary, ticket_overview")
    print(f"Read-only user: {RO_USER} (SELECT, SHOW VIEW only)")
    if args.no_env:
        print("DATABASE_URL (password hidden): " + ro_url.render_as_string(hide_password=True))
    else:
        update_env(ro_url.render_as_string(hide_password=False))
        print(f".env updated: DATABASE_URL -> {RO_USER} on {DB_NAME}, "
              f"BUSINESS_NOTES_PATH -> {NOTES_FILE} (old DATABASE_URL kept as a comment)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
