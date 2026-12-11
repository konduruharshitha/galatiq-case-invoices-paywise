"""UI smoke tests and plain-language wording for a non-technical finance user."""
import contextlib
import json
import io
import re
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from invoice_agents.db import Database
from invoice_agents.graph import process_invoice
from invoice_agents.models import Finding
from invoice_agents.plain import (
    OUTCOME_LABEL, SAMPLE_DESCRIPTIONS, TITLES, outcome_sentence, plain_finding, timeline,
)
from tests.conftest import ROOT

SAMPLES = sorted((ROOT / "data" / "invoices").iterdir()) + sorted((ROOT / "data" / "custom_invoices").iterdir())
ALL_CODES = set(re.findall(r'_f\(\s*"([a-z_]+)"', (ROOT / "invoice_agents" / "tools.py").read_text())) | {
    "extraction_disagreement", "model_concern"}
JARGON = re.compile(r"\b(llm|attempts?|policy|human_review|hard_fail|warning|fail|warn|inventory\.db|"
                    r"approve|reject)\b|_", re.I)


def quiet_run(path, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return process_invoice(path, llm=None, log_dir=None, **kw)


@pytest.fixture(scope="module")
def results():
    return {p.name: quiet_run(p) for p in SAMPLES}


# --- wording ----------------------------------------------------------------------------------
def test_every_finding_code_has_a_plain_title():
    assert len(ALL_CODES) > 30
    missing = ALL_CODES - set(TITLES)
    assert not missing, missing


@pytest.mark.parametrize("code", sorted(ALL_CODES))
def test_plain_wording_for_every_code_never_shows_the_raw_code(code):
    f = Finding(code=code, severity="warning", message=f"technical {code} message", tool="t")
    p = plain_finding(f)
    assert code not in p["title"] and code not in p["sentence"]
    assert "_" not in p["title"]


def test_findings_from_every_sample_read_plainly(results):
    seen = set()
    for name, r in results.items():
        for f in r.findings:
            seen.add(f.code)
            p = plain_finding(f)
            text = p["title"] + " " + p["sentence"]
            assert f.code not in text, (name, text)
            assert not re.search(r"\b(hard_fail|warning|requires_human|catalog_price)\b", text), (name, text)
            assert p["tone"] in ("serious", "caution", "note")
    assert len(seen) >= 12  # the samples exercise most of the checks


def test_outcome_sentences_are_plain(results):
    for name, r in results.items():
        s = outcome_sentence(r)
        head, _, body = s.partition(": ")
        assert head in ("Paid", "Rejected", "Held for a person"), (name, s)
        assert body and not JARGON.search(body.replace("can't", "")), (name, s)


@pytest.mark.parametrize("name,expected", [
    ("invoice_1002.txt", "Rejected: 20 GadgetX ordered but only 5 in stock"),
    ("invoice_1014.xml", "Held for a person: billed in euros, and we can't check prices in euros"),
    ("invoice_1001.txt", "Paid: every check passed"),
])
def test_example_banners(results, name, expected):
    assert outcome_sentence(results[name]) == expected


def test_revision_banner_states_the_difference():
    db = Database.fresh()
    quiet_run(ROOT / "data" / "invoices" / "invoice_1004.json", db=db)
    r = quiet_run(ROOT / "data" / "invoices" / "invoice_1004_revised.json", db=db)
    assert "the difference is $4,050.00" in outcome_sentence(r)


def test_timeline_steps_and_second_opinion_indent(results):
    titles = [s.title for s in timeline(results["invoice_1001.txt"])]
    assert titles == ["Reading the invoice", "Checking the facts", "Approval review", "Second opinion", "Payment"]
    from tests.fakes import OracleLLM
    with contextlib.redirect_stdout(io.StringIO()):
        r = process_invoice(ROOT / "data" / "invoices" / "invoice_1010.txt", log_dir=None,
                            llm=OracleLLM(critic_decision="human_review", critic_grounds="finding",
                                          critic_ref="price_mismatch"))
    challenged = [s for s in timeline(r) if s.state == "challenged"]
    assert challenged and challenged[0].indent and challenged[0].title == "Second opinion"


def test_sample_descriptions_cover_every_sample_and_hide_outcomes():
    assert {p.name for p in SAMPLES} <= set(SAMPLE_DESCRIPTIONS)
    for d in SAMPLE_DESCRIPTIONS.values():
        assert not re.search(r"\b(pay|paid|reject|review|expected)\b", d, re.I), d


# --- pages render -------------------------------------------------------------------------------
@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_DB_PATH", str(tmp_path / "ui.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60)
    at.run()
    assert not at.exception
    return at


def page_text(at) -> str:
    parts = [m.value for m in at.markdown] + [t.value for t in at.title] + [c.value for c in at.caption]
    parts += [x.value for x in at.success] + [x.value for x in at.error] + [x.value for x in at.warning]
    parts += [x.value for x in at.info] + [b.label for b in at.button]
    return "\n".join(str(p) for p in parts)


def visible_text(at) -> str:
    """Main-view text, excluding the Details for engineers expander."""
    hidden = {id(e) for x in at.expander if x.label == "Details for engineers" for e in _walk(x)}
    parts = []
    for e in _walk(at.main):
        if id(e) in hidden:
            continue
        try:
            v = getattr(e, "value", None)
        except Exception:
            v = None
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


def _walk(node):
    yield node
    for child in getattr(node, "children", {}).values():
        yield from _walk(child)


def test_home_page(app):
    text = page_text(app)
    assert "Paywise" in text
    assert "Checks supplier invoices, flags problems, and pays the safe ones" in text
    for step in ("Pick an invoice", "We check it", "It's paid, rejected, or sent to a person"):
        assert step in text
    assert "Try a sample invoice" in text
    for label in ("Paid", "Rejected", "Needs a person"):
        assert f'<div class="l">{label}</div>' in text
    assert "Invoices over $10,000 get a second review. Anything uncertain goes to a person." in \
        "\n".join(c.value for c in app.sidebar.caption)


@pytest.mark.parametrize("page", ["Process an invoice", "All results", "Needs a person"])
def test_other_pages_render_with_back_button(app, page):
    app.sidebar.radio[0].set_value(page).run()
    assert not app.exception
    assert app.button[0].label == "← Back to Home"
    app.button[0].click().run()
    assert app.session_state["page"] == "Home"


def test_try_sample_button_opens_process_page(app):
    next(b for b in app.button if b.label == "Try a sample invoice").click().run()
    assert app.session_state["page"] == "Process an invoice"


def test_check_an_invoice_shows_plain_result(app):
    app.sidebar.radio[0].set_value("Process an invoice").run()
    app.selectbox[0].set_value("1002 · Orders more than we have in stock").run()
    next(b for b in app.button if b.label == "Check this invoice").click().run()
    assert not app.exception
    text = visible_text(app)
    assert "Rejected: 20 GadgetX ordered but only 5 in stock" in text
    assert "Order larger than available stock" in text
    assert "What we found" in text and "What happened" in text
    for raw in ("insufficient_stock", "hard_fail", "human_review", "inventory.db", "llm", "policy"):
        assert raw not in text, raw
    labels = [x.label for x in app.expander]
    assert "What we read from the invoice" in labels and "Details for engineers" in labels
    # no expected outcomes anywhere in the dropdown
    assert not any(re.search(r"expected|→", o, re.I) for o in app.selectbox[0].options)


def test_needs_a_person_shows_difference_and_requires_note(app):
    app.sidebar.radio[0].set_value("Process an invoice").run()
    for label in ("1004 · Clean order (JSON)", "1004 · Revised version of an earlier invoice"):
        app.selectbox[0].set_value(label).run()
        next(b for b in app.button if b.label == "Check this invoice").click().run()
    app.sidebar.radio[0].set_value("Needs a person").run()
    text = page_text(app)
    assert "If you approve, we pay $4,050.00" in text
    assert "A changed version of an invoice we already have" in text
    next(b for b in app.button if b.label == "Reject").click().run()
    assert any("add a note" in e.value for e in app.error)
    next(b for b in app.button if b.label == "Approve and pay").click().run()
    assert not app.exception
    db = Database.open(Path(app.session_state["_db_path"]) if "_db_path" in app.session_state else
                       Path(__import__("os").environ["INVOICE_DB_PATH"]))
    paid = [r["total"] for r in db.ledger_rows("paid")]
    assert paid == [1890.0, 4050.0]


def test_all_results_page_summary_cards(app):
    app.sidebar.radio[0].set_value("All results").run()
    text = page_text(app)
    for label in ("Invoices processed", "Total paid", "Paid automatically", "Needs a person", "Money stopped"):
        assert f'<div class="l">{label}</div>' in text
    assert "Run all samples" in page_text(app)
    assert set(OUTCOME_LABEL.values()) == {"Paid", "Rejected", "Needs a person"}


def test_engineer_settings_survive_page_changes(app):
    # Regression: widget state is dropped off-page; the Grok/ledger settings must persist.
    app.sidebar.radio[0].set_value("Process an invoice").run()
    next(r for r in app.radio if r.label == "Ledger").set_value("Start fresh").run()
    app.sidebar.radio[0].set_value("All results").run()
    app.sidebar.radio[0].set_value("Home").run()
    assert app.session_state["ledger_mode"] == "Start fresh"
    assert app.session_state["use_grok"] is False  # no key in tests


# --- hold wording --------------------------------------------------------------------------------
def test_hold_without_findings_shows_second_reviewer_question():
    from invoice_agents.plain import SECOND_REVIEWER, hold_explanation
    why = hold_explanation([], ["critic: the vendor history shows two rejected invoices this month"],
                           "all mandatory checks passed | critic: the vendor history shows two rejected invoices")
    assert why["intro"] == SECOND_REVIEWER
    assert why["lines"] == ["The vendor history shows two rejected invoices this month."]
    # no questions recorded: still never the internal reason
    fallback = hold_explanation([], [], "all mandatory checks passed")
    assert fallback["intro"] == SECOND_REVIEWER
    assert "mandatory" not in " ".join(fallback["lines"]).lower()


def test_critic_hold_is_stored_and_shown_plainly(app):
    # A grounded Critic hold on clean 1001: no findings to show, only the reviewer's question.
    from tests.fakes import OracleLLM
    import os
    db = Database.open(Path(os.environ["INVOICE_DB_PATH"]))
    with contextlib.redirect_stdout(io.StringIO()):
        r = process_invoice(ROOT / "data" / "invoices" / "invoice_1001.txt", db=db, log_dir=None,
                            llm=OracleLLM(critic_decision="human_review"))
    assert r.outcome == "human_review"
    assert json.loads(db.review_items()[0]["review_questions"]) == ["model objection"]
    app.sidebar.radio[0].set_value("Needs a person").run()
    text = page_text(app)
    assert "Our second reviewer asked a question about this invoice:" in text
    assert "Model objection." in text
    assert "mandatory" not in text.lower() and "critic:" not in text.lower()


# --- payment history --------------------------------------------------------------------------
RAW = re.compile(r"critic:|approver|mandatory|policy|human_review|hard_fail|requires_human|_[a-z]|\| ", re.I)


def test_every_payment_history_note_is_plain():
    from tests.fakes import OracleLLM
    db = Database.fresh()
    for p in SAMPLES:
        quiet_run(p, db=db)
    with contextlib.redirect_stdout(io.StringIO()):  # a Critic-held row too
        process_invoice(ROOT / "data" / "invoices" / "invoice_1010.txt", db=Database.fresh(), log_dir=None,
                        llm=OracleLLM(critic_decision="human_review", critic_grounds="finding",
                                      critic_ref="price_mismatch"))
    rows = db.ledger_rows()
    assert len(rows) > 15
    for r in rows:
        assert r["plain_note"] and not RAW.search(r["plain_note"]), r["plain_note"]
    by_status = {r["status"]: r["plain_note"] for r in rows}
    assert by_status["paid"].startswith("Paid automatically")
    assert by_status["rejected"].startswith("Rejected:")
    assert by_status["pending_review"].startswith("Waiting for a person")


def test_person_decisions_are_plain_and_show_the_difference():
    from invoice_agents.review import approve_and_pay
    db = Database.fresh()
    quiet_run(ROOT / "data" / "invoices" / "invoice_1004.json", db=db)
    quiet_run(ROOT / "data" / "invoices" / "invoice_1004_revised.json", db=db)
    with contextlib.redirect_stdout(io.StringIO()):
        approve_and_pay(db, db.review_items()[0]["id"], "PO amendment confirmed")
    note = db.ledger_rows("paid")[-1]["plain_note"]
    assert note == ("Approved by a person: PO amendment confirmed. Paid the difference of $4,050.00 "
                    "(invoice $5,940.00, $1,890.00 already paid for the original).")


def test_payment_history_table_is_plain_and_truncated(app):
    from invoice_agents.plain import NOTE_PREVIEW
    app.sidebar.radio[0].set_value("Process an invoice").run()
    for label in ("Looks like fraud", "Totals don't add up", "Clean order (JSON)"):
        app.selectbox[0].set_value(next(o for o in app.selectbox[0].options if label in o)).run()
        next(b for b in app.button if b.label == "Check this invoice").click().run()
    app.sidebar.radio[0].set_value("All results").run()
    assert not app.exception
    history = next(df.value for df in app.dataframe if "Note" in df.value.columns and "When" in df.value.columns)
    for note in history["Note"]:
        assert len(note) <= NOTE_PREVIEW and not RAW.search(note), note
    assert any(n.endswith("…") for n in history["Note"])  # 1007's note is long
    assert "Payment history: full notes" in [x.label for x in app.expander]


def test_run_all_samples_is_offline_by_default(app):
    app.sidebar.radio[0].set_value("All results").run()
    box = next(c for c in app.checkbox if c.label == "Use Grok (takes several minutes)")
    assert box.value is False
    next(b for b in app.button if b.label == "Run all samples").click().run()
    assert not app.exception
    assert app.session_state["results"] and len(app.session_state["results"]) == len(SAMPLES)
    assert all(r["status"] in OUTCOME_LABEL for r in app.session_state["results"])


def test_sample_labels_are_numbered_and_unique():
    from invoice_agents.plain import sample_label
    labels = [sample_label(p.name) for p in SAMPLES]
    assert len(set(labels)) == len(labels)
    assert all(re.fullmatch(r"\d{4} · \S.*", l) for l in labels), labels
    assert "1002 · Orders more than we have in stock" in labels
    assert {"1011 · Clean order (PDF)", "1011 · Clean order (text)"} <= set(labels)
