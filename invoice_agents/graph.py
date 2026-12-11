"""LangGraph orchestration: a supervisor routes shared typed state between agents.

    ingest ─┬─(retry ≤2)─> ingest
            ├─(bad input)──────────────────────────────> reject
            ├─(unreadable / bad model output)──────────> human_review
            └─> validate ─> approve ─┬─> critic ─┬─(agree)────> pay | reject | human_review
                                     │           ├─(object, <2 rounds)─> approve (revise)
                                     │           └─(still disagree)───> human_review
                                     └─(reject <$10K, no critic needed)─> reject

Every agent returns to the supervisor; the supervisor is plain code, so
routing decisions are deterministic and logged.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from .agents.approval import approve
from .agents.base import Ctx, GraphState
from .agents.critic import critique
from .agents.ingestion import ingest
from .agents.payment import human_review, pay, reject
from .agents.validation import validate
from .config import MAX_CRITIC_ROUNDS, get_settings
from .db import Database
from .llm import LLM, get_llm
from .logging_utils import RunLogger
from .models import Finding, Invoice

TERMINAL = {"approve": "pay", "reject": "reject", "human_review": "human_review"}


def supervisor(state: GraphState, ctx: Ctx) -> dict:
    """Decide which agent acts next, from the shared state alone."""
    nxt, why, update = _route(state)
    update = {**update, "next": nxt, "mode": ctx.mode()}
    update["trace"] = [ctx.log("supervisor", "route", next=nxt, why=why)]
    return update


def _route(s: GraphState) -> tuple[str, str, dict]:
    if s.get("done"):
        return END, "outcome recorded", {}
    if s.get("final_decision"):
        node = TERMINAL[s["final_decision"]]
        return node, f"final decision {s['final_decision']}", {}

    status = s.get("ingest_status")
    if status is None:
        return "ingest", "new document", {}
    if status == "retry":
        return "ingest", f"self-correction retry: {s.get('ingest_feedback')}", {}
    if status == "input_rejected":
        reasons = [f"input guardrail: {s.get('ingest_error')}"]
        return "reject", reasons[0], {"final_decision": "reject", "final_reasons": reasons}
    if status == "escalate":
        reasons = [f"ingestion could not produce a trustworthy record: {s.get('ingest_error')}"]
        return "human_review", reasons[0], {"final_decision": "human_review", "final_reasons": reasons}

    if s.get("findings") is None:
        return "validate", "invoice extracted", {}
    if s.get("draft") is None:
        return "approve", "validation complete", {}
    if s.get("awaiting_critic"):
        return "critic", "draft needs critic review", {}

    rounds = s.get("critic_rounds") or []
    draft = s["draft"]
    if rounds and not rounds[-1]["agree"]:
        if len(rounds) < MAX_CRITIC_ROUNDS:
            return "approve", f"critic objected (round {len(rounds)}); approver revises", {}
        reasons = draft["reasons"] + [f"approver and critic still disagree after {len(rounds)} rounds: "
                                      + "; ".join(rounds[-1]["objections"])]
        return "human_review", "unresolved disagreement", {"final_decision": "human_review",
                                                            "final_reasons": reasons}
    decision = draft["decision"]
    reasons = list(draft["reasons"])
    for r in rounds:
        reasons += [f"critic: {o}" for o in r["objections"]]
    if decision != draft["rule_decision"] and not any(r["objections"] for r in rounds):
        reasons.append(f"approver tightened {draft['rule_decision']} to {decision}")
    return TERMINAL[decision], f"decision {decision}", {"final_decision": decision, "final_reasons": reasons}


def build_graph(ctx: Ctx):
    g = StateGraph(GraphState)
    g.add_node("supervisor", partial(supervisor, ctx=ctx))
    for name, fn in [("ingest", ingest), ("validate", validate), ("approve", approve), ("critic", critique),
                     ("pay", pay), ("reject", reject), ("human_review", human_review)]:
        g.add_node(name, partial(fn, ctx=ctx))
        g.add_edge(name, "supervisor")
    g.add_edge(START, "supervisor")
    g.add_conditional_edges("supervisor", lambda s: s["next"],
                            ["ingest", "validate", "approve", "critic", "pay", "reject", "human_review", END])
    return g.compile()


# --- public entry point ------------------------------------------------------------
@dataclass
class ProcessResult:
    file: str
    status: str                      # paid | rejected | needs_review
    decision: str                    # approve | reject | human_review
    reasons: list[str]
    mode: str
    invoice: Invoice | None = None
    findings: list[Finding] = field(default_factory=list)
    validation_summary: str = ""
    draft: dict | None = None
    critic_rounds: list[dict] = field(default_factory=list)
    payment: dict | None = None
    ingest_attempts: int = 0
    trace: list[dict] = field(default_factory=list)
    run_id: str = ""
    run_summary: dict = field(default_factory=dict)

    @property
    def outcome(self) -> str:
        """Short label used by evals: pay | reject | human_review."""
        return {"paid": "pay", "rejected": "reject", "needs_review": "human_review"}[self.status]

    def to_dict(self) -> dict:
        return {
            "file": self.file, "run_id": self.run_id, "mode": self.mode,
            "status": self.status, "decision": self.decision, "reasons": self.reasons,
            "invoice": self.invoice.model_dump(mode="json") if self.invoice else None,
            "findings": [f.model_dump() for f in self.findings],
            "validation_summary": self.validation_summary,
            "approval": self.draft, "critic_rounds": self.critic_rounds,
            "payment": self.payment, "ingest_attempts": self.ingest_attempts,
            "run_summary": self.run_summary,
        }


def open_persistent_db(path: Path | None = None) -> Database:
    """The on-disk inventory.db, seeded on first use."""
    db = Database.open(path or get_settings().db_path)
    if not db.all_items():
        db.seed_inventory()
    return db


class CountingLLM:
    """Wraps a model client to count calls for the run summary."""

    def __init__(self, inner: LLM):
        self.inner = inner
        self.name = getattr(inner, "name", "llm")
        self.calls = 0

    def chat(self, messages, tools=None, json_schema=None):
        self.calls += 1
        return self.inner.chat(messages, tools=tools, json_schema=json_schema)


FALLBACK_EVENTS = ("llm_unavailable", "llm_output_invalid", "llm_error_on_revise")


def process_invoice(path: str | Path, db: Database | None = None, llm: LLM | None | str = "auto",
                    log_dir: Path | None | str = "default", echo=None) -> ProcessResult:
    """Run one invoice through the multi-agent graph.

    db:  a Database (shared ledger) or None for an isolated in-memory one.
    llm: "auto" (Grok if XAI_API_KEY + XAI_MODEL are set), None (offline), or an LLM object.
    """
    settings = get_settings()
    if llm == "auto":
        llm = get_llm(settings)
    if log_dir == "default":
        log_dir = settings.log_dir
    own_db = db is None
    db = db or Database.fresh()
    run_id = uuid.uuid4().hex[:8]
    logger = RunLogger(Path(log_dir) if log_dir else None, run_id, secrets=(settings.api_key or "",), echo=echo)
    counter = CountingLLM(llm) if llm is not None else None
    ctx = Ctx(db=db, logger=logger, llm=counter)
    started = time.perf_counter()
    ctx.log("supervisor", "start", file=Path(path).name, mode=ctx.mode(),
            model=settings.model if llm is not None and settings.online else None)

    graph = build_graph(ctx)
    final: GraphState = graph.invoke({"file_path": str(path), "trace": []}, {"recursion_limit": 60})

    result = ProcessResult(
        file=Path(path).name,
        status=final["status"],
        decision=final["final_decision"],
        reasons=final.get("final_reasons") or [],
        mode=ctx.mode(),
        invoice=final.get("invoice"),
        findings=final.get("findings") or [],
        validation_summary=final.get("validation_summary", ""),
        draft=final.get("draft"),
        critic_rounds=final.get("critic_rounds") or [],
        payment=final.get("payment"),
        ingest_attempts=final.get("ingest_attempts", 0),
        trace=final.get("trace") or [],
        run_id=run_id,
    )
    fallbacks = [f"{e['agent']}:{e['event']}" for e in result.trace if e["event"] in FALLBACK_EVENTS]
    result.run_summary = {
        "run_id": run_id, "file": result.file, "outcome": result.outcome, "mode": result.mode,
        "duration_ms": round((time.perf_counter() - started) * 1000),
        "model_calls": counter.calls if counter else 0,
        "fallbacks": fallbacks, "ingest_attempts": result.ingest_attempts,
        "critic_rounds": len(result.critic_rounds),
    }
    ctx.log("supervisor", "finish", status=result.status, decision=result.decision, mode=result.mode)
    ctx.log("supervisor", "run_summary", **result.run_summary)
    if own_db:
        db.close()
    return result
