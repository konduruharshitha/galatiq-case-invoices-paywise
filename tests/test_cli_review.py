"""CLI entry point and human-review actions."""
import subprocess
import sys

import pytest

from invoice_agents.db import Database
from invoice_agents.graph import process_invoice
from invoice_agents.review import ReviewError, approve_and_pay, reject_item
from tests.conftest import INVOICE_DIR, ROOT


def cli(*args):
    env = {"PATH": "/usr/bin:/bin", "XAI_API_KEY": "", "XAI_MODEL": "", "LOG_DIR": "logs-test-cli"}
    return subprocess.run([sys.executable, str(ROOT / "main.py"), *args], capture_output=True, text=True,
                          cwd=ROOT, env=env)


def test_cli_single_invoice_offline():
    out = cli("--invoice_path=data/invoices/invoice_1014.xml", "--fresh", "--offline")
    assert out.returncode == 0, out.stderr
    assert "NEEDS HUMAN REVIEW" in out.stdout and "EUR" in out.stdout


def test_cli_all_has_zero_wrong_payments():
    out = cli("--all", "--offline")
    assert out.returncode == 0, out.stdout[-2000:]
    assert "wrong payments 0" in out.stdout
    assert "MISMATCH" not in out.stdout


def test_cli_shared_ledger_flags_duplicates():
    out = cli("--all", "--offline", "--shared-ledger")
    assert out.returncode == 0
    assert "identical invoice already processed" in out.stdout


@pytest.fixture(autouse=True, scope="module")
def _cleanup_cli_logs():
    yield
    import shutil
    shutil.rmtree(ROOT / "logs-test-cli", ignore_errors=True)


def test_review_approve_pays_once(capsys):
    db = Database.fresh()
    r = process_invoice(INVOICE_DIR / "invoice_1012.txt", db=db, llm=None, log_dir=None)
    assert r.outcome == "human_review"
    item = db.review_items()[0]
    approve_and_pay(db, item["id"], "checked the scan")
    assert "Paid 9975.0 to QuickShip Distributers" in capsys.readouterr().out
    assert db.is_paid("QuickShip Distributers", "INV-1012")
    with pytest.raises(ReviewError):
        approve_and_pay(db, item["id"])  # already resolved


def test_review_refuses_double_payment():
    db = Database.fresh()
    process_invoice(INVOICE_DIR / "invoice_1004.json", db=db, llm=None, log_dir=None)      # paid
    process_invoice(INVOICE_DIR / "invoice_1004_revised.json", db=db, llm=None, log_dir=None)  # queued
    item = db.review_items()[0]
    with pytest.raises(ReviewError, match="already paid"):
        approve_and_pay(db, item["id"])


def test_review_reject():
    db = Database.fresh()
    process_invoice(INVOICE_DIR / "invoice_1014.xml", db=db, llm=None, log_dir=None)
    item = db.review_items()[0]
    reject_item(db, item["id"], "no EUR payments")
    assert db.review_items() == []
    assert db.ledger_rows("rejected")[0]["reasons"] == "human rejected: no EUR payments"
