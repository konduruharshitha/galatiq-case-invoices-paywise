"""Payment agent and the two other terminal outcomes (reject, human review).

Tools: mock_payment, ledger_write. Payment runs only for approved invoices,
and a code gate re-checks the invariants immediately before money moves.
"""
from __future__ import annotations

import json

from ..models import Invoice
from ..plain import ledger_note
from .base import Ctx, GraphState

AGENT = "payment"


def mock_payment(vendor, amount):
    print(f"Paid {amount} to {vendor}")
    return {"status": "success"}


def _questions(state: GraphState) -> list[str]:
    return list(dict.fromkeys(o for r in state.get("critic_rounds") or [] for o in r.get("objections") or []))


def ledger_write(ctx: Ctx, inv: Invoice, status: str, decision: str, reasons: list[str],
                 state: GraphState | None = None) -> int:
    note = ledger_note(status, (state or {}).get("findings") or [], _questions(state or {}), " | ".join(reasons))
    return ctx.db.write_ledger(
        plain_note=note, currency=(inv.currency or "USD").upper() if inv else None,
        invoice_number=inv.invoice_number if inv else None,
        vendor=inv.vendor if inv else None,
        total=inv.total if inv else None,
        status=status, decision=decision, reasons=" | ".join(reasons),
        source_file=(inv.source_file if inv else None) or "",
        content_hash=inv.content_hash() if inv else None,
    )


def payment_gate(state: GraphState, ctx: Ctx) -> list[str]:
    """Last line of defence, in code. Any reason here blocks payment."""
    inv = state["invoice"]
    findings = state.get("findings") or []
    blocks = []
    if state.get("final_decision") != "approve":
        blocks.append("decision is not approve")
    if any(f.severity == "hard_fail" for f in findings):
        blocks.append("a hard check failed")
    if any(f.requires_human for f in findings):
        blocks.append("a finding requires human sign-off")
    if inv.total is None or inv.total <= 0:
        blocks.append("no positive amount to pay")
    if (inv.currency or "USD").upper() != "USD":
        blocks.append("non-USD currency")
    if not inv.vendor:
        blocks.append("no payee")
    if inv.invoice_number and ctx.db.is_paid(inv.vendor or "", inv.invoice_number):
        blocks.append("ledger shows this invoice is already paid")
    return blocks


def pay(state: GraphState, ctx: Ctx) -> dict:
    inv = state["invoice"]
    events = []
    blocks = payment_gate(state, ctx)
    events.append(ctx.log(AGENT, "payment_gate", passed=not blocks, blocks=blocks))
    if blocks:
        reasons = (state.get("final_reasons") or []) + [f"payment blocked: {b}" for b in blocks]
        return {"final_decision": "human_review", "final_reasons": reasons, "trace": events}

    result = mock_payment(inv.vendor, inv.total)
    events.append(ctx.log(AGENT, "tool:mock_payment", vendor=inv.vendor, amount=inv.total, result=result))
    if result.get("status") != "success":
        reasons = (state.get("final_reasons") or []) + [f"payment failed: {result}"]
        return {"final_decision": "human_review", "final_reasons": reasons, "trace": events}
    row = ledger_write(ctx, inv, "paid", "approve", state.get("final_reasons") or [], state)
    events.append(ctx.log(AGENT, "tool:ledger_write", ledger_id=row, status="paid"))
    return {"payment": {**result, "amount": inv.total, "vendor": inv.vendor, "ledger_id": row},
            "status": "paid", "done": True, "trace": events}


def reject(state: GraphState, ctx: Ctx) -> dict:
    inv = state.get("invoice")
    reasons = state.get("final_reasons") or []
    events = []
    if inv is not None:
        row = ledger_write(ctx, inv, "rejected", "reject", reasons, state)
        events.append(ctx.log("supervisor", "rejected", ledger_id=row, reasons=reasons))
    else:
        events.append(ctx.log("supervisor", "rejected_at_input", reasons=reasons))
    return {"status": "rejected", "done": True, "trace": events}


def human_review(state: GraphState, ctx: Ctx) -> dict:
    inv = state.get("invoice")
    reasons = state.get("final_reasons") or []
    row = None
    if inv is not None:
        row = ledger_write(ctx, inv, "pending_review", "human_review", reasons, state)
    qid = ctx.db.enqueue_review(
        invoice_number=inv.invoice_number if inv else None, vendor=inv.vendor if inv else None,
        total=inv.total if inv else None, currency=inv.currency if inv else None,
        source_file=(inv.source_file if inv else None) or state["file_path"].split("/")[-1],
        reasons=" | ".join(reasons), invoice_json=inv.model_dump_json() if inv else None,
        findings_json=json.dumps([f.model_dump() for f in state.get("findings") or []]), ledger_id=row,
        review_questions=json.dumps(_questions(state)),
    )
    events = [ctx.log("supervisor", "queued_for_human_review", queue_id=qid, ledger_id=row, reasons=reasons)]
    return {"status": "needs_review", "done": True, "trace": events}
