"""
shop_seed.py: create and populate the DemoShop SQLite database.

Two modes:

  - default (``python3 shop_seed.py``): idempotent first-boot seed.
    Skips if the DB file already exists and has the current schema;
    reseeds a DB with an older schema. This is what the container
    entrypoint runs.
  - ``--force`` (``python3 shop_seed.py --force``): restore an existing
    DB to seed state. Drop, recreate and repopulate in one transaction,
    so a tool call landing mid-reset either waits for the lock or sees
    the finished result, never a half-empty shop. It also refreshes the
    relative order dates, which otherwise age forever after first boot.

The MCP server mostly reads this DB; only ``start_return`` writes
(it inserts a returns row and flips the order to 'returned'). So
without a periodic ``--force`` every caller's RMAs accumulate for the
life of the volume. On the hosted demo that leaks one visitor's data
to the next, which is why ``shop_admin.py`` exposes the force path to
the nightly demo-reset cron.

The schema is minimal on purpose: enough to demo voice-driven order
lookups, status checks and return creation, without simulating a full
e-commerce backend. Cloners replace this with their own MCP server when
they're ready.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta
from typing import Any

DB_PATH = os.environ.get("SHOP_DB_PATH", "/app/shop.db")

# Seconds to wait out a concurrent tool call's lock before giving up. A
# reset is a handful of INSERTs, so anything near this is pathological.
SQLITE_TIMEOUT = 15.0


SCHEMA = """
CREATE TABLE customers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    phone       TEXT UNIQUE NOT NULL,        -- E.164: '+15551234567'
    name        TEXT NOT NULL,
    email       TEXT,
    tier        TEXT NOT NULL DEFAULT 'standard',  -- standard | gold | platinum
    created_at  TEXT NOT NULL
);

CREATE TABLE products (
    sku         TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    in_stock    INTEGER NOT NULL DEFAULT 0,  -- units on hand
    units_sold  INTEGER NOT NULL DEFAULT 0   -- lifetime sales: ranks "most popular"
);

CREATE TABLE orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id     INTEGER NOT NULL REFERENCES customers(id),
    status          TEXT NOT NULL,           -- pending | shipped | delivered | returned | cancelled
    total_cents     INTEGER NOT NULL,
    placed_at       TEXT NOT NULL,
    shipped_at      TEXT,
    delivered_at    TEXT,
    tracking_number TEXT,
    carrier         TEXT
);

CREATE TABLE order_items (
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    sku         TEXT NOT NULL REFERENCES products(sku),
    quantity    INTEGER NOT NULL,
    PRIMARY KEY (order_id, sku)
);

CREATE TABLE returns (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    rma_number   TEXT UNIQUE NOT NULL,
    reason       TEXT,
    created_at   TEXT NOT NULL,
    refund_cents INTEGER NOT NULL DEFAULT 0,
    refunded_at  TEXT                     -- NULL until the refund is issued
);

CREATE INDEX idx_customers_phone ON customers(phone);
CREATE INDEX idx_orders_customer ON orders(customer_id);
"""

# Drop order for a re-seed: children first, so it stays correct if a
# future schema turns ``PRAGMA foreign_keys`` on. DROP TABLE takes the
# table's indexes with it, so they need no separate handling.
_TABLES_CHILD_FIRST = ("returns", "order_items", "orders", "products", "customers")


def _sql_statements(script: str) -> list[str]:
    """Split a DDL script into individual statements.

    ``Connection.executescript`` is unusable on the reset path: it issues
    an implicit COMMIT before running, which would break the
    single-transaction guarantee. SCHEMA has no semicolons inside string
    literals or comments, so a plain split is enough. Keep it that way
    if you extend it.
    """
    return [stmt.strip() for stmt in script.split(';') if stmt.strip()]


# n days ago as an ISO timestamp, for the relative dates in the seed data.
def _days_ago(n: int) -> str:
    return (datetime.utcnow() - timedelta(days=n)).isoformat(timespec='seconds') + 'Z'


CUSTOMERS = [
    # phone, name, email, tier
    ("+15551234567", "Eric Sample",   "eric@example.com",   "platinum"),
    ("+15555678901", "Alice Demo",    "alice@example.com",  "gold"),
    ("+15558675309", "Jenny Tutone",  "jenny@example.com",  "standard"),
    ("+15550100100", "Test Caller",   "test@example.com",   "standard"),
    ("+15552223344", "Rita Returner", "rita@example.com",   "gold"),
    # Four customers with the same three orders each (below), so a scripted
    # test call about a return, a missing delivery, a faulty item or a late
    # refund has a real order to give the agent. Appended, and kept in this
    # order: the order numbers 11-22 are quoted by test callers.
    ("+12025550143", "Emily Carter",  "emily@example.com",  "standard"),
    ("+12025550144", "Mark Sullivan", "mark@example.com",   "standard"),
    ("+12025550145", "Megan Brooks",  "megan@example.com",  "gold"),
    ("+12025550146", "Sofia Herrera", "sofia@example.com",  "standard"),
]

PRODUCTS = [
    # sku, name, price_cents, in_stock, units_sold
    # units_sold ranks popularity; the AI's "most popular product" answer is
    # whichever row leads this ranking, so keep exactly one clear leader.
    ("HDPH-001",  "Wireless Over-Ear Headphones",        14999, 42,  1284),
    ("HDPH-002",  "True Wireless Earbuds",                7999, 0,    946),  # out of stock
    ("CABL-USBC", "USB-C Charging Cable, 2m",             1299, 318,  812),
    ("STND-LAP",  "Adjustable Laptop Stand",              4999, 17,   401),
    ("KEYB-MECH", "Mechanical Keyboard, Tactile",        12900, 8,    377),
    ("MOUS-ERG",  "Ergonomic Vertical Mouse",             6499, 0,    289),  # out of stock
    ("WBCM-4K",   "4K Webcam, Auto-focus",                9900, 23,   512),
    ("HUB-USB",   "7-Port USB Hub w/ Power",              3499, 60,   244),
]

# Orders are written in chronological seed groups so we can reference
# the right customer_id by ordinal (1-indexed). (customer_idx_1based,
# status, days_ago, items=[(sku, qty)], carrier, tracking_number), and for a
# returned order optionally how many days ago its refund went out (default:
# a week after the return was opened).
ORDERS = [
    # Eric: platinum, frequent buyer
    (1, "delivered", 28, [("KEYB-MECH", 1), ("CABL-USBC", 2)], "UPS",   "1Z999AA10123456784"),
    (1, "delivered", 14, [("HDPH-001", 1)],                   "FedEx", "775598284156"),
    (1, "shipped",    3, [("STND-LAP", 1), ("HUB-USB", 1)],   "UPS",   "1Z999AA10123456900"),
    # Alice: gold, returning customer (and has a return)
    (2, "delivered", 35, [("WBCM-4K", 1)],                    "FedEx", "775598284200"),
    (2, "returned",  21, [("HDPH-002", 1)],                   "UPS",   "1Z999AA10123456850"),
    (2, "shipped",    2, [("MOUS-ERG", 1), ("CABL-USBC", 1)], "UPS",   "1Z999AA10123456901"),
    # Jenny: standard, one recent order
    (3, "delivered", 10, [("HDPH-001", 1), ("CABL-USBC", 3)], "USPS",  "9400111202555842761234"),
    # Test Caller: for cloners' synthetic test calls
    (4, "shipped",    1, [("HUB-USB", 2)],                    "UPS",   "1Z999AA10123457001"),
    # Rita: a pending order and an earlier return
    (5, "pending",    0, [("KEYB-MECH", 1), ("WBCM-4K", 1)],  None,    None),
    (5, "returned",  45, [("HDPH-001", 1)],                   "FedEx", "775598284001"),
] + [
    order
    for n, customer in enumerate((6, 7, 8, 9))
    for order in (
        # Two weeks ago: earbuds and headphones (a return, a pairing fault,
        # "delivered but never arrived", a double charge).
        (customer, "delivered", 14, [("HDPH-002", 1), ("HDPH-001", 1)], "UPS",   f"1Z999AA1012345{7100 + n}"),
        # A month ago: webcam and keyboard (a fault on either).
        (customer, "delivered", 30, [("WBCM-4K", 1), ("KEYB-MECH", 1)], "FedEx", f"77559828{4300 + n}"),
        # Sent back three weeks ago, refunded late (two days ago): the refund
        # that has not arrived, with a real answer to "where is it".
        (customer, "returned",  26, [("HUB-USB", 1)],                   "UPS",   f"1Z999AA1012345{7200 + n}", 2),
    )
]


def _populate(cur: sqlite3.Cursor) -> dict[str, int]:
    """Insert the seed rows into a freshly-created schema.

    The caller owns the transaction. Returns per-table row counts.
    """
    # Customers
    now = _days_ago(0)
    for phone, name, email, tier in CUSTOMERS:
        cur.execute(
            "INSERT INTO customers (phone, name, email, tier, created_at) VALUES (?, ?, ?, ?, ?)",
            (phone, name, email, tier, now),
        )

    # Products
    for sku, name, price_cents, in_stock, units_sold in PRODUCTS:
        cur.execute(
            "INSERT INTO products (sku, name, price_cents, in_stock, units_sold)"
            " VALUES (?, ?, ?, ?, ?)",
            (sku, name, price_cents, in_stock, units_sold),
        )

    # Orders + items + returns (where applicable)
    rma_serial = 1
    for cust_idx, status, days_ago, items, carrier, tracking, *refunded in ORDERS:
        placed = _days_ago(days_ago)
        # Derive shipped/delivered timestamps from the status.
        shipped_at = _days_ago(max(days_ago - 1, 0)) if status in {
            "shipped", "delivered", "returned"
        } else None
        delivered_at = _days_ago(max(days_ago - 3, 0)) if status in {
            "delivered", "returned"
        } else None

        # Compute total from product prices.
        prices = {sku: price for sku, _, price, _, _ in PRODUCTS}
        total = sum(prices[sku] * qty for sku, qty in items)

        cur.execute(
            """INSERT INTO orders
               (customer_id, status, total_cents, placed_at, shipped_at,
                delivered_at, tracking_number, carrier)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cust_idx, status, total, placed, shipped_at, delivered_at, tracking, carrier),
        )
        order_id = cur.lastrowid
        for sku, qty in items:
            cur.execute(
                "INSERT INTO order_items (order_id, sku, quantity) VALUES (?, ?, ?)",
                (order_id, sku, qty),
            )
        if status == "returned":
            returned_days = max(days_ago - 5, 0)
            refund_days = refunded[0] if refunded else max(returned_days - 7, 0)
            cur.execute(
                "INSERT INTO returns (order_id, rma_number, reason, created_at,"
                " refund_cents, refunded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (order_id, f"RMA-2026-{rma_serial:04d}", "demo seed: customer changed mind",
                 _days_ago(returned_days), total, _days_ago(refund_days)),
            )
            rma_serial += 1

    return {
        'customers': len(CUSTOMERS),
        'products': len(PRODUCTS),
        'orders': len(ORDERS),
        'returns': rma_serial - 1,
    }


def _schema_current() -> bool:
    """True when the existing DB matches the schema this seed writes.

    Checks only the newest columns: ``products.units_sold`` (the
    most-popular-product ranking) and ``returns.refunded_at`` (lets an
    order lookup say where a refund is). Extend the check when SCHEMA
    next changes.
    """
    try:
        conn = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(products)")}
            cols |= {row[1] for row in conn.execute("PRAGMA table_info(returns)")}
        finally:
            conn.close()
    except sqlite3.Error:
        return False  # unreadable or corrupt: reseed
    return {"units_sold", "refunded_at"} <= cols


# Sample customers whose names changed, by phone: (name before, name and
# email now). A shop seeded before the change is brought up to date in place,
# keeping its orders, so a lookup by phone gives the name the caller gives.
_RENAMED = {
    "+12025550143": ("Nina Patel", "Emily Carter", "emily@example.com"),
    "+12025550144": ("Marcus Lee", "Mark Sullivan", "mark@example.com"),
    "+12025550145": ("Dana Reyes", "Megan Brooks", "megan@example.com"),
}


def _rename_customers() -> None:
    try:
        conn = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT)
        try:
            with conn:
                for phone, (before, name, email) in _RENAMED.items():
                    conn.execute(
                        "UPDATE customers SET name = ?, email = ? WHERE phone = ? AND name = ?",
                        (name, email, phone, before))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"DemoShop: could not update sample customer names: {exc}", flush=True)


def seed(force: bool = False) -> dict[str, Any]:
    """Create and populate the DB. Returns a summary dict.

    ``force=False`` (the first-boot path the entrypoint runs): no-op when
    the DB file already exists. ``force=True``: drop, recreate and
    repopulate in one transaction, restoring seed state over a live DB.
    """
    existed = os.path.exists(DB_PATH)
    if existed and not force:
        if _schema_current():
            _rename_customers()
            print(f"DemoShop DB already exists at {DB_PATH}; skipping seed.", flush=True)
            return {'seeded': False, 'reason': 'db_exists', 'db_path': DB_PATH}
        # A DB from before a schema change (e.g. products.units_sold) would
        # crash the tools that expect the new column. This is disposable demo
        # data (on the hosted demo the nightly cron wipes it anyway), so a
        # schema upgrade just means "reseed".
        print(
            f"DemoShop DB at {DB_PATH} predates the current schema; re-seeding.",
            flush=True,
        )
        force = True

    print(
        f"{'Re-seeding' if existed else 'Seeding'} DemoShop DB at {DB_PATH}…",
        flush=True,
    )

    # isolation_level=None turns off the driver's implicit transaction
    # handling so we can drive BEGIN/COMMIT ourselves, DDL included.
    # BEGIN IMMEDIATE takes the write lock up front instead of
    # discovering a conflict halfway through the rebuild.
    conn = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT, isolation_level=None)
    try:
        conn.execute('BEGIN IMMEDIATE')
        try:
            for table in _TABLES_CHILD_FIRST:
                conn.execute(f'DROP TABLE IF EXISTS {table}')
            for stmt in _sql_statements(SCHEMA):
                conn.execute(stmt)
            counts = _populate(conn.cursor())
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise
    finally:
        conn.close()

    print(
        f"Seeded {counts['customers']} customers, {counts['products']} products, "
        f"{counts['orders']} orders.",
        flush=True,
    )
    print("Demo customers (callable phones for the AI to look up):", flush=True)
    for phone, name, _, tier in CUSTOMERS:
        print(f"  {phone}  {name}  ({tier})", flush=True)
    return {'seeded': True, 'reset': existed, 'db_path': DB_PATH, **counts}


if __name__ == "__main__":
    # --force / --reset restores an existing DB to seed state (see the
    # module docstring); no flag = the idempotent first-boot seed.
    seed(force=any(arg in ('--force', '--reset') for arg in sys.argv[1:]))
