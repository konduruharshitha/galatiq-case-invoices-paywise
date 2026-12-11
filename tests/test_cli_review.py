"""CLI entry point and human-review actions."""
import subprocess
import sys

import pytest

from invoice_agents.db import Database
from invoice_agents.graph import process_invoice
from invoice_agents.review import ReviewError, amount_due, approve_and_pay, reject_item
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


def test_revision_explains_difference_and_pays_only_the_difference(capsys):
    db = Database.fresh()
    process_invoice(INVOICE_DIR / "invoice_1004.json", db=db, llm=None, log_dir=None)          # pays 1,890
    rev = process_invoice(INVOICE_DIR / "invoice_1004_revised.json", db=db, llm=None, log_dir=None)
    assert rev.outcome == "human_review"
    dup = next(f for f in rev.findings if f.code == "revised_duplicate")
    assert dup.message == ("The original INV-1004 was already paid $1,890.00; this revision totals "
                           "$5,940.00, so the difference is $4,050.00")
    assert dup.details["difference"] == 4050.0

    item = db.review_items()[0]
    due = amount_due(db, item)
    assert (due.amount, due.already_paid, due.invoice_total) == (4050.0, 1890.0, 5940.0)
    capsys.readouterr()
    result = approve_and_pay(db, item["id"], "PO amendment confirmed")
    assert result["amount"] == 4050.0
    assert "Paid 4050.0 to Precision Parts Ltd." in capsys.readouterr().out
    paid = [r["total"] for r in db.ledger_rows("paid")]
    assert paid == [1890.0, 4050.0] and sum(paid) == 5940.0  # never the full 5,940 on top of 1,890

    # A second review item for the same revision can never pay again.
    db.enqueue_review(invoice_number="INV-1004", vendor="Precision Parts Ltd.", total=5940.0, currency="USD",
                      source_file="invoice_1004_revised.json", reasons="again",
                      invoice_json=rev.invoice.model_dump_json())
    again = db.review_items()[0]
    assert amount_due(db, again).amount == 0
    with pytest.raises(ReviewError, match="nothing left to pay"):
        approve_and_pay(db, again["id"])
    assert sum(r["total"] for r in db.ledger_rows("paid")) == 5940.0


def test_revision_alone_explains_without_ledger():
    # With an empty ledger (eval mode) the revision is still held, for its revision marker.
    r = process_invoice(INVOICE_DIR / "invoice_1004_revised.json", llm=None, log_dir=None)
    assert r.outcome == "human_review"
    assert {f.code for f in r.findings} >= {"revised_invoice"}


def test_reject_requires_a_note():
    db = Database.fresh()
    process_invoice(INVOICE_DIR / "invoice_1014.xml", db=db, llm=None, log_dir=None)
    with pytest.raises(ReviewError, match="note is required"):
        reject_item(db, db.review_items()[0]["id"], "  ")


def test_review_reject():
    db = Database.fresh()
    process_invoice(INVOICE_DIR / "invoice_1014.xml", db=db, llm=None, log_dir=None)
    item = db.review_items()[0]
    reject_item(db, item["id"], "no EUR payments")
    assert db.review_items() == []
    assert db.ledger_rows("rejected")[0]["reasons"] == "human rejected: no EUR payments"
