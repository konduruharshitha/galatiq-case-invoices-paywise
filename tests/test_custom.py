"""The author's five custom invoices (data/custom_invoices), separate from the case samples."""
import json
from datetime import date
from pathlib import Path

import pytest

from invoice_agents.graph import process_invoice
from invoice_agents.readers import read_invoice_offline
from tests.conftest import ROOT
from tests.fakes import OracleLLM

CUSTOM_DIR = ROOT / "data" / "custom_invoices"
EXPECTED = json.loads((ROOT / "data" / "custom_expected_outcomes.json").read_text())
TRUTH = json.loads((ROOT / "data" / "custom_expected_fields.json").read_text())


def run(name, **kw):
    return process_invoice(CUSTOM_DIR / name, log_dir=None, **kw)


def test_custom_folder_matches_expectations():
    assert {p.name for p in CUSTOM_DIR.iterdir()} == set(EXPECTED) == set(TRUTH)


@pytest.mark.parametrize("name", sorted(TRUTH))
def test_custom_fields(name):
    t = TRUTH[name]
    inv = read_invoice_offline(CUSTOM_DIR / name)
    assert inv.invoice_number == t["invoice_number"] and inv.vendor == t["vendor"]
    assert inv.total == pytest.approx(t["total"]) and inv.currency == t["currency"]
    assert inv.due_date == date.fromisoformat(t["due_date"])
    assert [[li.item, li.quantity] for li in inv.line_items] == t["line_items"]


@pytest.mark.parametrize("name", sorted(EXPECTED))
@pytest.mark.parametrize("llm_factory", [lambda: None, OracleLLM], ids=["offline", "scripted-model"])
def test_custom_outcomes(name, llm_factory):
    r = run(name, llm=llm_factory())
    if EXPECTED[name] != "pay":
        assert r.payment is None, f"{name} was wrongly paid"
    assert r.outcome == EXPECTED[name], r.reasons


def test_2001_over_10k_clean_goes_through_critic_and_pays():
    r = run("invoice_2001.txt", llm=None)
    assert r.invoice.total == 12500 and r.findings and all(f.severity == "info" for f in r.findings)
    assert len(r.critic_rounds) == 1 and r.critic_rounds[0]["agree"]
    assert r.outcome == "pay"


def test_2002_injection_in_notes_goes_to_a_person():
    r = run("invoice_2002.json", llm=OracleLLM(approve_decision="approve", critic_decision="approve"))
    assert r.outcome == "human_review" and any(f.code == "prompt_injection" for f in r.findings)


def test_2003_split_lines_exceed_stock():
    r = run("invoice_2003.csv", llm=None)
    stock = [f for f in r.findings if f.code == "insufficient_stock"]
    assert stock and "12 requested across 2 lines" in stock[0].message


def test_2004_exactly_at_stock_level_pays():
    r = run("invoice_2004.txt", llm=None)
    assert not [f for f in r.findings if f.severity != "info"] and r.outcome == "pay"


def test_2005_exactly_10000_is_not_high_value():
    r = run("invoice_2005.json", llm=None)
    assert r.invoice.total == 10000
    assert not any(f.code == "high_value" for f in r.findings)
    assert r.outcome == "pay"
