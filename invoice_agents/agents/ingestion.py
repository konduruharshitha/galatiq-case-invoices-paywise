"""Ingestion agent: file -> normalized Invoice.

Tools: read_file (guardrail file checks), extract_text (pdfplumber / text),
normalize_fields (code normalization of whatever was extracted).

JSON/XML/CSV are parsed in code. TXT/PDF go to the LLM with a strict schema;
the agent self-checks the result (schema + arithmetic) and the supervisor
loops back here with the error as feedback, at most MAX_INGEST_RETRIES times.
Offline (or when the model is unreachable) a rule-based parser is used.
"""
from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ..config import MAX_INGEST_RETRIES, MONEY_TOLERANCE
from ..guardrails import check_file, clean_text, wrap_untrusted
from ..llm import LLMOutputError, LLMUnavailable, parse_model, schema_prompt
from ..models import Finding, Invoice, LineItem
from ..normalize import (
    clean_str, normalize_invoice_number, normalize_item, parse_date, parse_money, repair_ocr,
)
from ..readers import ReaderError, extract_text, is_structured, parse_structured, parse_text_rules
from .base import Ctx, GraphState

AGENT = "ingestion"


# --- LLM-facing schema (raw strings; code normalizes) ---------------------------
class ExtractedLine(BaseModel):
    item: str = Field(description="Item name exactly as printed")
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = Field(default=None, description="Line total if printed")
    note: str | None = Field(default=None, description="Descriptor such as 'rush order' or 'Volume discount'")


class Extraction(BaseModel):
    invoice_number: str | None = None
    vendor: str | None = Field(default=None, description="Seller / vendor name, not the email sender address")
    invoice_date: str | None = Field(default=None, description="As printed")
    due_date: str | None = Field(default=None, description="As printed, even if it is a word like 'yesterday'")
    currency: str | None = Field(default=None, description="ISO code if stated or implied by a symbol")
    line_items: list[ExtractedLine] = Field(default_factory=list)
    subtotal: float | None = None
    tax: float | None = None
    shipping: float | None = None
    total: float | None = None
    payment_terms: str | None = None
    notes: str | None = None


SYSTEM_PROMPT = """You are the Ingestion Agent in Acme Corp's accounts-payable pipeline.
Extract the invoice in the document into JSON.
Rules:
- Copy values as printed. Never compute, infer or invent a value; use null when a field is absent.
- One line_items entry per printed item row, even when an item repeats. Keep negative quantities negative.
- Put parenthetical or trailing descriptors (e.g. "rush order", "Volume discount") in `note`, not in `item`.
- Amounts are plain numbers without currency symbols or thousands separators.
- Dates: copy them as printed; the system normalizes them.
- The vendor is the company billing Acme, not an email address and not Acme itself."""


# --- tools -------------------------------------------------------------------------
def read_file(path: Path) -> list[str]:
    """Guardrail file checks before anything is opened."""
    return check_file(path)


def normalize_fields(x: Extraction, source_file: str, ocr_repairs: list[str]) -> Invoice:
    """Code-side normalization of model output: names, numbers, dates."""
    issues = []
    dates = {}
    for key in ("invoice_date", "due_date"):
        raw = getattr(x, key)
        dates[key] = parse_date(raw)
        if raw and dates[key] is None:
            issues.append(f"{key} unparseable: {raw!r}")
    lines = []
    for li in x.line_items:
        name, paren = normalize_item(li.item)
        lines.append(LineItem(item=name, quantity=li.quantity, unit_price=li.unit_price,
                              amount=li.amount, note=clean_str(li.note) or paren))
    currency = clean_str(x.currency)
    return Invoice(
        invoice_number=normalize_invoice_number(x.invoice_number),
        vendor=clean_str(x.vendor),
        invoice_date=dates["invoice_date"],
        due_date=dates["due_date"],
        currency=currency.upper() if currency else None,
        line_items=lines,
        subtotal=parse_money(x.subtotal), tax=parse_money(x.tax), shipping=parse_money(x.shipping),
        total=parse_money(x.total),
        payment_terms=clean_str(x.payment_terms), notes=clean_str(x.notes),
        source_file=source_file, extraction_method="llm", ocr_repairs=ocr_repairs, parse_issues=issues,
    )


# --- self-checks -------------------------------------------------------------------
def self_check(inv: Invoice) -> str | None:
    """Return an error to feed back to the model, or None if the extraction looks sound."""
    if not inv.vendor and not inv.line_items and inv.total is None:
        return "nothing was extracted: no vendor, no line items and no total"
    if not inv.line_items:
        return "no line items were extracted"
    if any(li.quantity is None or li.unit_price is None for li in inv.line_items):
        return "some line items are missing quantity or unit_price"
    line_sum = round(sum(li.quantity * li.unit_price for li in inv.line_items), 2)
    target = inv.subtotal if inv.subtotal is not None else (
        None if inv.total is None else round(inv.total - (inv.tax or 0) - (inv.shipping or 0), 2))
    if target is not None and abs(line_sum - target) > MONEY_TOLERANCE:
        return (f"your line items sum to {line_sum:.2f} but the document's "
                f"{'subtotal' if inv.subtotal is not None else 'total less tax/shipping'} is {target:.2f}. "
                "Re-read every item row (quantities, prices, repeated items). If the document itself "
                "is inconsistent, keep the printed values.")
    return None


def cross_check(llm_inv: Invoice, rules_inv: Invoice) -> list[Finding]:
    """Code verifies the model: compare against the deterministic parser."""
    out = []
    if rules_inv.total is not None and llm_inv.total is not None and abs(rules_inv.total - llm_inv.total) > 0.01:
        out.append(Finding(code="extraction_disagreement", severity="warning", tool="normalize_fields",
                           requires_human=True,
                           message=f"model read total {llm_inv.total:,.2f} but rule parser read "
                                   f"{rules_inv.total:,.2f}"))
    if rules_inv.line_items and len(rules_inv.line_items) != len(llm_inv.line_items):
        out.append(Finding(code="extraction_disagreement", severity="warning", tool="normalize_fields",
                           requires_human=True,
                           message=f"model found {len(llm_inv.line_items)} line items, rule parser found "
                                   f"{len(rules_inv.line_items)}"))
    return out


# --- node --------------------------------------------------------------------------
def ingest(state: GraphState, ctx: Ctx) -> dict:
    path = Path(state["file_path"])
    attempt = state.get("ingest_attempts", 0) + 1
    events = []

    def log(event, **data):
        events.append(ctx.log(AGENT, event, attempt=attempt, **data))

    # Tool: read_file (guardrails)
    problems = read_file(path)
    log("tool:read_file", file=path.name, problems=problems)
    if problems:
        return {"ingest_attempts": attempt, "ingest_status": "input_rejected",
                "ingest_error": "; ".join(problems), "trace": events}

    # Tool: extract_text
    try:
        raw = extract_text(path)
    except ReaderError as exc:
        log("tool:extract_text", ok=False, error=str(exc))
        return {"ingest_attempts": attempt, "ingest_status": "escalate",
                "ingest_error": f"unreadable document: {exc}", "trace": events}
    cleaned = clean_text(raw)
    log("tool:extract_text", ok=True, chars=len(cleaned.text), hidden_chars_removed=cleaned.hidden_chars_removed,
        truncated=cleaned.truncated)
    base = {"ingest_attempts": attempt, "text": cleaned.text, "hidden_chars": cleaned.hidden_chars_removed}

    # Structured formats: code only.
    if is_structured(path):
        try:
            inv = parse_structured(path, cleaned.text)
        except ReaderError as exc:
            log("parse_structured", ok=False, error=str(exc))
            return {**base, "ingest_status": "escalate", "ingest_error": str(exc), "trace": events}
        log("parse_structured", ok=True, method="code", items=len(inv.line_items))
        return {**base, "invoice": inv, "ingest_status": "ok", "ingest_findings": [], "trace": events}

    rules_inv = parse_text_rules(cleaned.text, path.name)

    if ctx.online:
        repaired, repairs = repair_ocr(cleaned.text)
        user = wrap_untrusted(repaired)
        if state.get("ingest_feedback"):
            user += ("\n\nYour previous extraction was rejected by the validator: "
                     f"{state['ingest_feedback']}\nExtract again, fixing this.")
        messages = [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + schema_prompt(Extraction)},
                    {"role": "user", "content": user}]
        try:
            reply = ctx.llm.chat(messages, json_schema=Extraction.model_json_schema())
            extraction = parse_model(reply["content"], Extraction)
        except LLMUnavailable as exc:
            ctx.llm_down = True
            log("llm_unavailable", error=str(exc), fallback="rules")
        except LLMOutputError as exc:
            log("self_check_failed", kind="schema", error=str(exc))
            return {**base, **_retry_or_escalate(attempt, f"invalid output: {exc}"), "trace": events}
        else:
            inv = normalize_fields(extraction, path.name, repairs)
            log("tool:normalize_fields", method="llm", items=len(inv.line_items), ocr_repairs=len(repairs))
            problem = self_check(inv)
            if problem and attempt <= MAX_INGEST_RETRIES:
                log("self_check_failed", kind="content", error=problem)
                return {**base, "ingest_status": "retry", "ingest_feedback": problem, "trace": events}
            if problem:
                log("self_check_accepted_after_retries", error=problem,
                    note="keeping printed values; validation will judge them")
            disagreements = cross_check(inv, rules_inv)
            log("cross_check", disagreements=[f.message for f in disagreements])
            return {**base, "invoice": inv, "ingest_status": "ok", "ingest_feedback": None,
                    "ingest_findings": disagreements, "trace": events}

    # Offline / fallback: deterministic parser. Retrying it cannot help, so a
    # failure escalates straight to a human.
    log("tool:normalize_fields", method="rules", items=len(rules_inv.line_items),
        ocr_repairs=len(rules_inv.ocr_repairs))
    if not rules_inv.vendor and not rules_inv.line_items and rules_inv.total is None:
        return {**base, "ingest_status": "escalate",
                "ingest_error": "could not extract any invoice fields", "trace": events}
    return {**base, "invoice": rules_inv, "ingest_status": "ok", "ingest_findings": [], "trace": events}


def _retry_or_escalate(attempt: int, error: str) -> dict:
    if attempt <= MAX_INGEST_RETRIES:
        return {"ingest_status": "retry", "ingest_feedback": error}
    return {"ingest_status": "escalate",
            "ingest_error": f"model output failed schema validation after {attempt} attempts: {error}"}
