"""Shared typed state, run context and decision helpers for all agents."""
from __future__ import annotations

import operator
from dataclasses import dataclass, field
from typing import Annotated, Literal, TypedDict

from ..db import Database
from ..llm import LLM
from ..logging_utils import RunLogger
from ..models import Finding, Invoice

Decision = Literal["approve", "human_review", "reject"]
_RANK = {"approve": 0, "human_review": 1, "reject": 2}


def stricter(a: str, b: str) -> str:
    return a if _RANK[a] >= _RANK[b] else b


def clamp_model_decision(current: str, proposed: str | None) -> str:
    """Tighten-only rule for anything a model proposes.

    A model can move approve -> human_review, but it can never loosen a
    decision, and it cannot reject on its own (a model-only rejection without
    a failed hard check goes to a human instead).
    """
    if proposed not in _RANK:
        return current
    capped = "human_review" if proposed == "reject" else proposed
    return stricter(current, capped)


class GraphState(TypedDict, total=False):
    file_path: str
    mode: str                         # online | offline | offline-fallback
    # ingestion
    text: str                         # cleaned document text (never logged in full)
    hidden_chars: int
    ingest_attempts: int
    ingest_status: str                # ok | retry | escalate | input_rejected
    ingest_error: str | None
    ingest_feedback: str | None       # error message fed back to the model on retry
    invoice: Invoice | None
    ingest_findings: list[Finding]
    # validation
    findings: list[Finding]
    validation_summary: str
    tools_called: list[str]
    # approval / critic
    draft: dict                       # {decision, rule_decision, reasoning, source}
    awaiting_critic: bool
    critic_rounds: list[dict]
    # outcome
    final_decision: str
    final_reasons: list[str]
    payment: dict | None
    status: str                       # paid | rejected | needs_review
    done: bool
    next: str
    trace: Annotated[list[dict], operator.add]


@dataclass
class Ctx:
    """Per-run dependencies handed to every agent (not part of the state)."""

    db: Database
    logger: RunLogger
    llm: LLM | None = None
    llm_down: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def online(self) -> bool:
        return self.llm is not None and not self.llm_down

    def mode(self) -> str:
        if self.llm is None:
            return "offline"
        return "offline-fallback" if self.llm_down else "online"

    def log(self, agent: str, event: str, **data) -> dict:
        return self.logger.log(agent, event, **data)


def invoice_facts(inv: Invoice) -> dict:
    """The verified, normalized invoice record given to the Approver and Critic.

    Free-text vendor notes are left out on purpose: risky phrases in them are
    already summarized as findings, and omitting them shrinks the injection surface.
    """
    return {
        "invoice_number": inv.invoice_number, "vendor": inv.vendor,
        "invoice_date": str(inv.invoice_date) if inv.invoice_date else None,
        "due_date": str(inv.due_date) if inv.due_date else None,
        "currency": inv.currency or "not stated (policy: treated as USD)",
        "payment_terms": inv.payment_terms, "revision": inv.revision,
        "line_items": [{"item": li.item, "quantity": li.quantity, "unit_price": li.unit_price,
                        "amount": li.amount, "note": li.note} for li in inv.line_items],
        "subtotal": inv.subtotal, "tax": inv.tax, "shipping": inv.shipping, "total": inv.total,
        "source_format": (inv.source_file or "").rsplit(".", 1)[-1],
    }


def finding_lines(findings: list[Finding], *, severities=("hard_fail", "warning", "info")) -> list[str]:
    return [f"[{f.severity}{' | human' if f.requires_human else ''}] {f.code}: {f.message}"
            for f in findings if f.severity in severities]
