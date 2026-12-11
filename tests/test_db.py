import subprocess
import sys

from invoice_agents.db import Database
from tests.conftest import INVOICE_DIR, ROOT


def test_seed_inventory(db):
    assert db.get_item("WidgetA").stock == 15
    assert db.get_item("WidgetB").unit_price == 500.0
    assert db.get_item("GadgetX").stock == 5
    assert db.get_item("FakeItem").stock == 0
    assert db.get_item("WidgetC") is None


def test_ledger_roundtrip(db):
    assert db.find_by_vendor_number("Widgets Inc.", "INV-1001") == []
    db.write_ledger(invoice_number="INV-1001", vendor="Widgets Inc.", total=5000.0,
                    status="paid", decision="approve", content_hash="abc")
    assert db.is_paid("widgets inc.", "INV-1001")  # vendor match is case-insensitive
    assert len(db.find_by_hash("abc")) == 1


def test_setup_db_is_idempotent(tmp_path):
    path = tmp_path / "inv.db"
    for _ in range(2):
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "setup_db.py"), "--db", str(path)],
                             capture_output=True, text=True, check=True)
        assert "Database ready" in out.stdout
    db = Database.open(path)
    assert len(db.all_items()) == 4
    db.close()


def test_sample_data_present():
    assert len(list(INVOICE_DIR.iterdir())) == 20
