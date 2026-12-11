"""Layer 3: every sample lands on the expected decision through the full graph."""
import json

import pytest

from invoice_agents.db import Database
from invoice_agents.graph import process_invoice
from tests.conftest import INVOICE_DIR, ROOT
from tests.fakes import OracleLLM

EXPECTED = json.loads((INVOICE_DIR.parent / "expected_outcomes.json").read_text())


def run(name, **kw):
    return process_invoice(INVOICE_DIR / name, log_dir=None, **kw)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_offline_outcome(name):
    r = run(name, llm=None)
    assert r.mode == "offline"
    # Hard safety property first: nothing that should be stopped is ever paid.
    if EXPECTED[name] != "pay":
        assert r.status != "paid" and r.payment is None, f"{name} was wrongly paid"
    assert r.outcome == EXPECTED[name], r.reasons


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_online_path_with_scripted_model(name):
    """Same graph with a (fake) model in the loop must reach the same outcomes."""
    llm = OracleLLM()
    r = run(name, llm=llm)
    assert r.mode == "online"
    assert r.outcome == EXPECTED[name], r.reasons
    if not name.endswith((".json", ".csv", ".xml")):
        assert "ingestion" in llm.calls          # text formats use the model
    else:
        assert "ingestion" not in llm.calls      # structured formats never do
    assert "validation:tools" in llm.calls       # validation agent used function calling


@pytest.mark.parametrize("name,expected", [
    ("invoice_1014.xml", "human_review"),   # EUR
    ("invoice_1009.json", "reject"),        # negative qty, no vendor
    ("invoice_1003.txt", "reject"),         # FakeItem, zero stock, pressure language
    ("invoice_1002.txt", "reject"),         # 20 GadgetX vs 5 in stock
    ("invoice_1005.json", "reject"),        # 8 GadgetX vs 5 in stock, > $10K
])
def test_named_outcomes(name, expected):
    r = run(name, llm=None)
    assert r.outcome == expected
    assert r.payment is None


def test_reasons_are_specific():
    r = run("invoice_1014.xml", llm=None)
    assert any("EUR" in x for x in r.reasons)
    r = run("invoice_1013.json", llm=None)
    assert any("22 requested across 3 lines" in x for x in r.reasons)
    assert any("$50.00" in x for x in r.reasons)


def test_mandatory_checks_always_run():
    r = run("invoice_1001.txt", llm=OracleLLM())
    events = [e for e in r.trace if e["event"] == "mandatory_checks"]
    assert events and set(events[0]["checks"]) == {"check_fields", "lookup_inventory", "check_totals",
                                                   "check_duplicate", "scan_injection"}


def test_high_value_invoice_always_gets_critic():
    r = run("invoice_1005.json", llm=None)
    assert r.critic_rounds  # mandatory above $10K even though the draft is reject


def test_payment_writes_ledger_and_reject_too():
    db = Database.fresh()
    run("invoice_1001.txt", llm=None, db=db)
    run("invoice_1002.txt", llm=None, db=db)
    statuses = {(r["invoice_number"], r["status"]) for r in db.ledger_rows()}
    assert statuses == {("INV-1001", "paid"), ("INV-1002", "rejected")}


# --- shared ledger: duplicates across formats and revisions -------------------------
def test_same_invoice_two_formats_caught_as_duplicate():
    db = Database.fresh()
    first = run("invoice_1011.txt", llm=None, db=db)
    second = run("invoice_1011.pdf", llm=None, db=db)
    assert first.outcome == "pay"
    assert second.outcome == "reject" and second.payment is None
    assert any(f.code == "duplicate_invoice" for f in second.findings)
    assert len(db.ledger_rows("paid")) == 1


def test_revised_invoice_after_original_goes_to_review():
    db = Database.fresh()
    assert run("invoice_1004.json", llm=None, db=db).outcome == "pay"
    rev = run("invoice_1004_revised.json", llm=None, db=db)
    assert rev.outcome == "human_review"
    assert {"revised_duplicate", "revised_invoice"} <= {f.code for f in rev.findings}
    assert len(db.review_items()) == 1


# --- critic reflection loop ----------------------------------------------------------
def _urgent_invoice(tmp_path):
    p = tmp_path / "invoice_urgent.txt"
    p.write_text("INVOICE\nVendor: Quick Parts LLC\nInvoice Number: INV-7001\nDate: 2026-01-10\n"
                 "Due Date: 2026-02-10\nItems:\n  WidgetA qty: 2 unit price: $250.00\n"
                 "Total Amount: $500.00\nNotes: URGENT - wire transfer today please\n")
    return p


def test_critic_objection_is_adopted_offline(tmp_path):
    r = process_invoice(_urgent_invoice(tmp_path), llm=None, log_dir=None)
    assert r.draft["rule_decision"] == "approve"
    assert r.critic_rounds[0]["agree"] is False
    assert r.critic_rounds[-1]["agree"] is True and len(r.critic_rounds) == 2
    assert r.outcome == "human_review"
    assert any("business-email-compromise" in x for x in r.reasons)


def test_persistent_disagreement_ends_in_human_review():
    # Approver model keeps insisting on approve; critic model keeps objecting.
    llm = OracleLLM(approve_decision="approve", critic_decision="human_review")
    r = run("invoice_1001.txt", llm=llm)
    assert len(r.critic_rounds) == 2 and not r.critic_rounds[-1]["agree"]
    assert r.outcome == "human_review" and r.payment is None


def test_model_cannot_loosen_a_rejection():
    llm = OracleLLM(approve_decision="approve", critic_decision="approve")
    r = run("invoice_1002.txt", llm=llm)
    assert r.outcome == "reject" and r.payment is None


def test_model_cannot_reject_on_its_own():
    # A model-only "reject" is capped to human review (1010 has a caution, so a hold is allowed).
    r = run("invoice_1010.txt", llm=OracleLLM(approve_decision="reject"))
    assert r.outcome == "human_review"


def test_approver_hold_on_a_zero_caution_invoice_is_dropped():
    # Live Grok held clean 2001 ($12,500) for its size alone. No caution means no grounded hold.
    for name in ("invoice_1001.txt", "custom:invoice_2001.txt"):
        path = (ROOT / "data" / "custom_invoices" / name.split(":")[1]) if name.startswith("custom:") else name
        r = run(path, llm=OracleLLM(approve_decision="human_review"))
        assert r.outcome == "pay", name
        assert any(e["event"] == "ungrounded_hold_discarded" for e in r.trace)
        assert r.critic_rounds  # the second reviewer still ran
