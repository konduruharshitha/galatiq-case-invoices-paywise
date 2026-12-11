"""Critic holds must be grounded; run summaries are recorded per invoice."""
import json

from invoice_agents.agents.critic import Objection, grounded
from invoice_agents.db import Database
from invoice_agents.graph import process_invoice
from invoice_agents.models import Finding
from tests.conftest import INVOICE_DIR
from tests.fakes import DownLLM, OracleLLM


def run(name, **kw):
    return process_invoice(INVOICE_DIR / name, log_dir=None, **kw)


def test_vague_invoice_objection_cannot_hold_a_zero_finding_invoice():
    # The live failure mode: the critic objects to the due date on clean 1001.
    llm = OracleLLM(critic_decision="human_review", critic_grounds="invoice", critic_ref="due_date")
    r = run("invoice_1001.txt", llm=llm)
    assert r.outcome == "pay"
    assert r.critic_rounds[0]["agree"] and r.critic_rounds[0]["discarded"]
    assert "lookup" in r.critic_rounds[0]["discarded"][0]["why"]
    assert any(e["event"] == "ungrounded_objections_discarded" for e in r.trace)


def test_lookup_grounded_objection_can_hold_a_clean_invoice():
    r = run("invoice_1001.txt", llm=OracleLLM(critic_decision="human_review"))  # grounds=lookup
    assert r.outcome == "human_review" and r.payment is None


def test_finding_grounded_objection_holds_when_finding_exists():
    llm = OracleLLM(critic_decision="human_review", critic_grounds="finding", critic_ref="price_mismatch")
    assert run("invoice_1010.txt", llm=llm).outcome == "human_review"


def test_citing_a_finding_that_does_not_exist_is_discarded():
    llm = OracleLLM(critic_decision="human_review", critic_grounds="finding", critic_ref="total_mismatch")
    assert run("invoice_1010.txt", llm=llm).outcome == "pay"


def test_grounded_helper_rules():
    warn = [Finding(code="price_mismatch", severity="warning", message="m", tool="t")]
    info = [Finding(code="currency_assumed", severity="info", message="m", tool="t")]
    facts = {"due_date": "2026-02-01", "vendor": "V"}
    obj = [Objection(claim="c", grounds="invoice", ref="due_date")]
    assert grounded(obj, warn, facts, set())[0] == ["c"]       # invoice grounds ok when a caution exists
    assert grounded(obj, info, facts, set())[0] == []          # but not on a clean invoice
    lk = [Objection(claim="c", grounds="lookup", ref="vendor_history")]
    assert grounded(lk, info, facts, set())[0] == []           # lookup must actually have been called
    assert grounded(lk, info, facts, {"vendor_history"})[0] == ["c"]


def test_critic_uses_vendor_history_lookup_online_and_offline():
    llm = OracleLLM()
    r = run("invoice_1001.txt", llm=llm)
    assert "critic:tools" in llm.calls
    assert any(e["event"] == "llm_tool:vendor_history" for e in r.trace)
    off = run("invoice_1001.txt", llm=None)
    assert any(e["event"] == "tool:vendor_history" for e in off.trace)


def test_vendor_history_reflects_ledger():
    db = Database.fresh()
    run("invoice_1001.txt", llm=None, db=db)
    r = run("invoice_1016.json", llm=None, db=db)   # same vendor, Widgets Inc.
    # 1016 is rejected under $10K, so no critic; check the tool directly instead
    from invoice_agents.tools import vendor_history
    h = vendor_history(db, "Widgets Inc.")
    assert h["paid"] == 1 and h["rejected"] == 1 and h["total_paid"] == 5000.0
    assert r.outcome == "reject"


# --- run summaries --------------------------------------------------------------------
def test_run_summary_offline_online_and_fallback():
    off = run("invoice_1001.txt", llm=None).run_summary
    assert off["mode"] == "offline" and off["model_calls"] == 0 and off["fallbacks"] == []
    assert off["duration_ms"] >= 0 and off["run_id"]

    on = run("invoice_1001.txt", llm=OracleLLM()).run_summary
    assert on["mode"] == "online" and on["model_calls"] >= 5

    down = run("invoice_1001.txt", llm=DownLLM()).run_summary
    assert down["mode"] == "offline-fallback" and down["model_calls"] == 1
    assert down["fallbacks"] == ["ingestion:llm_unavailable"]


def test_every_log_line_has_run_id(tmp_path):
    r = process_invoice(INVOICE_DIR / "invoice_1004.json", llm=OracleLLM(), log_dir=tmp_path)
    lines = [json.loads(x) for x in next(tmp_path.glob("*.jsonl")).read_text().splitlines()]
    assert lines and all(x["run_id"] == r.run_id for x in lines)
    summary = [x for x in lines if x["event"] == "run_summary"]
    assert summary and summary[0]["model_calls"] == r.run_summary["model_calls"]
