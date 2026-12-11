"""Create (or repair) inventory.db. Safe to run any number of times.

    python scripts/setup_db.py            # create tables, upsert seed inventory
    python scripts/setup_db.py --reset-ledger   # also clear payment history and held invoices
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from invoice_agents.config import get_settings  # noqa: E402
from invoice_agents.db import Database  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=None, help="Path to the SQLite file (default from .env / inventory.db)")
    parser.add_argument("--reset-ledger", action="store_true", help="Delete all payment history and held invoices (demo reset)")
    args = parser.parse_args()

    path = Path(args.db) if args.db else get_settings().db_path
    db = Database.open(path)
    db.seed_inventory()
    if args.reset_ledger:
        db.conn.execute("DELETE FROM ledger")
        db.conn.execute("DELETE FROM review_queue")
        db.conn.commit()

    print(f"Database ready: {path}")
    for rec in db.all_items():
        price = f"${rec.unit_price:,.2f}" if rec.unit_price is not None else "n/a"
        print(f"  {rec.item:<10} stock={rec.stock:<4} price={price}")
    print(f"  ledger rows: {len(db.ledger_rows())}, held invoices: {len(db.review_items())}")
    db.close()


if __name__ == "__main__":
    main()
