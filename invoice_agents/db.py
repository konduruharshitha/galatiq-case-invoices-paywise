"""SQLite access: inventory lookups and the payment/audit ledger.

`Database` wraps one connection. Use `Database.open(path)` for the persistent
file and `Database.fresh()` for an isolated in-memory copy (used by evals and
`main.py --all` so every invoice starts with an empty ledger).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SEED_INVENTORY: list[tuple[str, int, float | None]] = [
    ("WidgetA", 15, 250.00),
    ("WidgetB", 10, 500.00),
    ("GadgetX", 5, 750.00),
    ("FakeItem", 0, None),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory (
    item       TEXT PRIMARY KEY,
    stock      INTEGER NOT NULL,
    unit_price REAL
);
CREATE TABLE IF NOT EXISTS ledger (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT,
    vendor         TEXT,
    total          REAL,
    status         TEXT NOT NULL,   -- paid | rejected | pending_review
    decision       TEXT NOT NULL,   -- approve | reject | human_review
    reasons        TEXT,
    source_file    TEXT,
    timestamp      TEXT NOT NULL,
    content_hash   TEXT
);
CREATE TABLE IF NOT EXISTS review_queue (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT,
    vendor         TEXT,
    total          REAL,
    currency       TEXT,
    source_file    TEXT,
    reasons        TEXT,
    status         TEXT NOT NULL DEFAULT 'open',   -- open | approved | rejected
    resolution     TEXT,
    created        TEXT NOT NULL,
    resolved       TEXT,
    invoice_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_vendor_number ON ledger(vendor, invoice_number);
CREATE INDEX IF NOT EXISTS idx_ledger_hash ON ledger(content_hash);
"""


@dataclass(frozen=True)
class InventoryRecord:
    item: str
    stock: int
    unit_price: float | None


class Database:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.row_factory = sqlite3.Row

    # ---- construction -------------------------------------------------
    @classmethod
    def open(cls, path: str | Path) -> "Database":
        db = cls(sqlite3.connect(str(path), check_same_thread=False))
        db.init_schema()
        return db

    @classmethod
    def fresh(cls) -> "Database":
        """In-memory database with seeded inventory and an empty ledger."""
        db = cls(sqlite3.connect(":memory:", check_same_thread=False))
        db.init_schema()
        db.seed_inventory()
        return db

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def seed_inventory(self) -> None:
        """Idempotent: upserts the seed rows so re-running restores known stock."""
        self.conn.executemany(
            "INSERT INTO inventory(item, stock, unit_price) VALUES (?, ?, ?) "
            "ON CONFLICT(item) DO UPDATE SET stock=excluded.stock, unit_price=excluded.unit_price",
            SEED_INVENTORY,
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- inventory ----------------------------------------------------
    def get_item(self, item: str) -> InventoryRecord | None:
        row = self.conn.execute(
            "SELECT item, stock, unit_price FROM inventory WHERE item = ?", (item,)
        ).fetchone()
        return InventoryRecord(row["item"], row["stock"], row["unit_price"]) if row else None

    def all_items(self) -> list[InventoryRecord]:
        rows = self.conn.execute("SELECT item, stock, unit_price FROM inventory ORDER BY item")
        return [InventoryRecord(r["item"], r["stock"], r["unit_price"]) for r in rows]

    # ---- ledger -------------------------------------------------------
    def find_by_vendor_number(self, vendor: str, invoice_number: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM ledger WHERE lower(vendor) = lower(?) AND invoice_number = ? ORDER BY id",
            (vendor, invoice_number),
        )
        return [dict(r) for r in rows]

    def find_by_hash(self, content_hash: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM ledger WHERE content_hash = ? ORDER BY id", (content_hash,)
        )
        return [dict(r) for r in rows]

    def is_paid(self, vendor: str, invoice_number: str) -> bool:
        return any(r["status"] == "paid" for r in self.find_by_vendor_number(vendor, invoice_number))

    def write_ledger(
        self,
        *,
        invoice_number: str | None,
        vendor: str | None,
        total: float | None,
        status: str,
        decision: str,
        reasons: str = "",
        source_file: str = "",
        content_hash: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO ledger(invoice_number, vendor, total, status, decision, reasons, "
            "source_file, timestamp, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                invoice_number, vendor, total, status, decision, reasons, source_file,
                datetime.now(timezone.utc).isoformat(timespec="seconds"), content_hash,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_ledger_status(self, row_id: int, status: str, decision: str, reasons: str) -> None:
        self.conn.execute("UPDATE ledger SET status = ?, decision = ?, reasons = ? WHERE id = ?",
                          (status, decision, reasons, row_id))
        self.conn.commit()

    # ---- review queue ---------------------------------------------------
    def enqueue_review(self, *, invoice_number, vendor, total, currency, source_file, reasons,
                       invoice_json) -> int:
        cur = self.conn.execute(
            "INSERT INTO review_queue(invoice_number, vendor, total, currency, source_file, reasons, "
            "created, invoice_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (invoice_number, vendor, total, currency, source_file, reasons,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), invoice_json),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def review_items(self, status: str | None = "open") -> list[dict]:
        if status:
            rows = self.conn.execute("SELECT * FROM review_queue WHERE status = ? ORDER BY id", (status,))
        else:
            rows = self.conn.execute("SELECT * FROM review_queue ORDER BY id")
        return [dict(r) for r in rows]

    def resolve_review(self, review_id: int, status: str, resolution: str) -> None:
        self.conn.execute(
            "UPDATE review_queue SET status = ?, resolution = ?, resolved = ? WHERE id = ?",
            (status, resolution, datetime.now(timezone.utc).isoformat(timespec="seconds"), review_id),
        )
        self.conn.commit()

    def ledger_rows(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.conn.execute("SELECT * FROM ledger WHERE status = ? ORDER BY id", (status,))
        else:
            rows = self.conn.execute("SELECT * FROM ledger ORDER BY id")
        return [dict(r) for r in rows]
