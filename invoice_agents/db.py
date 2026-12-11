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
    content_hash   TEXT,
    plain_note     TEXT,
    currency       TEXT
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
    invoice_json   TEXT,
    findings_json  TEXT,
    ledger_id      INTEGER,
    review_questions TEXT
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
        ledger_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(ledger)")}
        for col in ("plain_note", "currency"):  # older inventory.db files
            if col not in ledger_cols:
                self.conn.execute(f"ALTER TABLE ledger ADD COLUMN {col} TEXT")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(review_queue)")}
        for col, kind in (("findings_json", "TEXT"), ("ledger_id", "INTEGER"), ("review_questions", "TEXT")):  # older inventory.db files
            if col not in cols:
                self.conn.execute(f"ALTER TABLE review_queue ADD COLUMN {col} {kind}")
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
        plain_note: str | None = None,
        currency: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO ledger(invoice_number, vendor, total, status, decision, reasons, "
            "source_file, timestamp, content_hash, plain_note, currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                invoice_number, vendor, total, status, decision, reasons, source_file,
                datetime.now(timezone.utc).isoformat(timespec="seconds"), content_hash, plain_note, currency,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def set_plain_note(self, row_id: int, note: str) -> None:
        self.conn.execute("UPDATE ledger SET plain_note = ? WHERE id = ?", (note, row_id))
        self.conn.commit()

    def update_ledger_status(self, row_id: int, status: str, decision: str, reasons: str,
                             total: float | None = None) -> None:
        if total is None:
            self.conn.execute("UPDATE ledger SET status = ?, decision = ?, reasons = ? WHERE id = ?",
                              (status, decision, reasons, row_id))
        else:
            self.conn.execute("UPDATE ledger SET status = ?, decision = ?, reasons = ?, total = ? WHERE id = ?",
                              (status, decision, reasons, total, row_id))
        self.conn.commit()

    def ledger_row(self, row_id: int | None) -> dict | None:
        if row_id is None:
            return None
        r = self.conn.execute("SELECT * FROM ledger WHERE id = ?", (row_id,)).fetchone()
        return dict(r) if r else None

    def absorb(self, other: "Database") -> None:
        """Copy the ledger and open review items of a one-off (fresh) run into this database.

        Used by the UI so 'Start fresh' checks still show up in history and in Needs a person.
        Re-running the same file does not copy the same outcome twice.
        """
        id_map: dict[int, int] = {}
        for r in other.ledger_rows():
            same = self.find_by_hash(r["content_hash"]) if r["content_hash"] else []
            match = next((x for x in same if x["status"] == r["status"] and x["source_file"] == r["source_file"]), None)
            if match:
                id_map[r["id"]] = match["id"]
                continue
            id_map[r["id"]] = self.write_ledger(
                invoice_number=r["invoice_number"], vendor=r["vendor"], total=r["total"], status=r["status"],
                decision=r["decision"], reasons=r["reasons"], source_file=r["source_file"],
                content_hash=r["content_hash"], plain_note=r.get("plain_note"), currency=r.get("currency"))
        open_keys = {(x["source_file"], x["invoice_number"]) for x in self.review_items()}
        for it in other.review_items():
            if (it["source_file"], it["invoice_number"]) in open_keys:
                continue
            self.enqueue_review(invoice_number=it["invoice_number"], vendor=it["vendor"], total=it["total"],
                                currency=it["currency"], source_file=it["source_file"], reasons=it["reasons"],
                                invoice_json=it["invoice_json"], findings_json=it.get("findings_json"),
                                ledger_id=id_map.get(it.get("ledger_id")),
                                review_questions=it.get("review_questions"))

    # ---- review queue ---------------------------------------------------
    def enqueue_review(self, *, invoice_number, vendor, total, currency, source_file, reasons,
                       invoice_json, findings_json: str | None = None, ledger_id: int | None = None,
                       review_questions: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO review_queue(invoice_number, vendor, total, currency, source_file, reasons, "
            "created, invoice_json, findings_json, ledger_id, review_questions) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (invoice_number, vendor, total, currency, source_file, reasons,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), invoice_json, findings_json, ledger_id,
             review_questions),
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
