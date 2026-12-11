"""Deterministic validation tools.

Every function here is plain code: the validation agent's LLM may call them
(and extra lookups) through function calling, but `run_mandatory_checks`
always runs all of them in code, so the model can never skip a check or
soften a hard failure.
"""
from __future__ import annotations

from collections import defaultdict

from .config import HIGH_VALUE_THRESHOLD, MAX_QUANTITY, MONEY_TOLERANCE, PRICE_TOLERANCE
from .db import Database
from .guardrails import scan_injection, scan_pressure
from .models import Finding, Invoice


def _f(code, severity, message, tool, requires_human=False, **details) -> Finding:
    return Finding(code=code, severity=severity, message=message, tool=tool, requires_human=requires_human,
                   details=details)


def _money(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


# --- lookup_inventory -----------------------------------------------------------
def lookup_inventory(db: Database, item: str) -> dict:
    """Raw lookup for one item (also exposed to the LLM as a tool)."""
    rec = db.get_item(item)
    if rec is None:
        return {"item": item, "found": False}
    return {"item": rec.item, "found": True, "stock": rec.stock, "unit_price": rec.unit_price}


def check_inventory(db: Database, invoice: Invoice) -> list[Finding]:
    """Items exist, are in stock, and the quantity summed across ALL lines fits."""
    tool = "lookup_inventory"
    findings: list[Finding] = []
    requested: dict[str, float] = defaultdict(float)
    for li in invoice.line_items:
        requested[li.item] += li.quantity or 0
        rec = db.get_item(li.item)
        if rec and rec.unit_price and li.unit_price is not None:
            diff = abs(li.unit_price - rec.unit_price) / rec.unit_price
            if diff > PRICE_TOLERANCE + 1e-9:
                findings.append(_f("price_mismatch", "warning",
                                   f"{li.item} billed at {_money(li.unit_price)} vs catalog "
                                   f"{_money(rec.unit_price)} ({diff:.0%} difference)", tool,
                                   item=li.item, billed=li.unit_price, catalog=rec.unit_price, pct=round(diff, 4)))

    for item, qty in requested.items():
        rec = db.get_item(item)
        if rec is None:
            findings.append(_f("unknown_item", "hard_fail", f"{item} is not in the inventory catalog", tool,
                               item=item))
        elif rec.stock <= 0:
            findings.append(_f("out_of_stock", "hard_fail",
                               f"{item} has zero stock; billing for {qty:g} units is suspicious", tool,
                               item=item, requested=qty))
        elif qty > rec.stock:
            lines = sum(1 for li in invoice.line_items if li.item == item)
            where = f" across {lines} lines" if lines > 1 else ""
            findings.append(_f("insufficient_stock", "hard_fail",
                               f"{item}: {qty:g} requested{where} but only {rec.stock} in stock", tool,
                               item=item, requested=qty, stock=rec.stock, lines=lines))
    if not invoice.line_items:
        findings.append(_f("no_line_items", "hard_fail", "invoice has no line items", tool))
    return findings


# --- check_totals ------------------------------------------------------------------
def check_totals(invoice: Invoice) -> list[Finding]:
    """Line amount = qty * price; subtotal = sum of lines; total = subtotal + tax + shipping."""
    tool = "check_totals"
    findings: list[Finding] = []
    tol = MONEY_TOLERANCE

    line_sum = 0.0
    for i, li in enumerate(invoice.line_items, 1):
        if li.quantity is None or li.unit_price is None:
            findings.append(_f("line_incomplete", "hard_fail",
                               f"line {i} ({li.item}) is missing quantity or unit price", tool, line=i, item=li.item))
            continue
        expected = round(li.quantity * li.unit_price, 2)
        line_sum += expected
        if li.amount is not None and abs(li.amount - expected) > tol:
            findings.append(_f("line_amount_mismatch", "hard_fail",
                               f"line {i} ({li.item}): {li.quantity:g} x {_money(li.unit_price)} = "
                               f"{_money(expected)}, invoice says {_money(li.amount)}", tool,
                               line=i, item=li.item, expected=expected, stated=li.amount))
    line_sum = round(line_sum, 2)

    if invoice.subtotal is not None and abs(invoice.subtotal - line_sum) > tol:
        findings.append(_f("subtotal_mismatch", "hard_fail",
                           f"line items sum to {_money(line_sum)} but subtotal says {_money(invoice.subtotal)}",
                           tool, lines_sum=line_sum, stated=invoice.subtotal))

    base = invoice.subtotal if invoice.subtotal is not None else line_sum
    expected_total = round(base + (invoice.tax or 0) + (invoice.shipping or 0), 2)
    if invoice.total is None:
        findings.append(_f("missing_total", "hard_fail", "invoice total is missing; cannot determine amount", tool))
    elif abs(invoice.total - expected_total) > tol:
        parts = [f"subtotal {_money(base)}"]
        if invoice.tax:
            parts.append(f"tax {_money(invoice.tax)}")
        if invoice.shipping:
            parts.append(f"shipping {_money(invoice.shipping)}")
        calc = " + ".join(parts) + f" = {_money(expected_total)}" if len(parts) > 1 else parts[0]
        findings.append(_f("total_mismatch", "hard_fail",
                           f"expected total from {calc}, but total says {_money(invoice.total)} "
                           f"(off by {_money(invoice.total - expected_total)})", tool,
                           expected=expected_total, stated=invoice.total))
    return findings


# --- check_duplicate ---------------------------------------------------------------
def check_duplicate(db: Database, vendor: str | None, invoice_number: str | None,
                    content_hash: str, total: float | None = None) -> list[Finding]:
    """Exact re-submission -> hard fail. Same number with different content -> human review."""
    tool = "check_duplicate"
    findings: list[Finding] = []
    same_hash = db.find_by_hash(content_hash)
    same_number = db.find_by_vendor_number(vendor or "", invoice_number or "") if invoice_number else []
    if same_hash:
        prev = same_hash[-1]
        findings.append(_f("duplicate_invoice", "hard_fail",
                           f"identical invoice already processed ({prev['source_file']}, status {prev['status']})",
                           tool, previous_file=prev["source_file"], previous_status=prev["status"]))
    elif same_number:
        prev = same_number[-1]
        paid = round(sum(r["total"] or 0 for r in same_number if r["status"] == "paid"), 2)
        if paid and total is not None:
            diff = round(total - paid, 2)
            findings.append(_f("revised_duplicate", "warning",
                               f"The original {invoice_number} was already paid {_money(paid)}; this revision "
                               f"totals {_money(total)}, so the difference is {_money(diff)}",
                               tool, requires_human=True, original_paid=paid, revised_total=total,
                               difference=diff, previous_file=prev["source_file"]))
        else:
            findings.append(_f("revised_duplicate", "warning",
                               f"{invoice_number} from {vendor} was already processed ({prev['source_file']}, "
                               f"status {prev['status']}) with different content; confirm which version is valid",
                               tool, requires_human=True, previous_file=prev["source_file"],
                               previous_status=prev["status"]))
    return findings


# --- scan_injection ----------------------------------------------------------------
def check_text_risks(text: str, hidden_chars_removed: int = 0) -> list[Finding]:
    """Prompt-injection phrases force human review; pressure terms raise risk."""
    findings: list[Finding] = []
    inj = scan_injection(text)
    if inj:
        findings.append(_f("prompt_injection", "warning",
                           f"document contains instruction-like text: {', '.join(repr(h) for h in inj)}",
                           "scan_injection", requires_human=True, phrases=list(inj)))
    if hidden_chars_removed:
        findings.append(_f("hidden_characters", "warning",
                           f"{hidden_chars_removed} hidden/control characters were removed",
                           "scan_injection", requires_human=bool(inj), count=hidden_chars_removed))
    pres = scan_pressure(text)
    if pres:
        findings.append(_f("pressure_language", "warning",
                           f"payment-pressure language: {', '.join(repr(h) for h in pres)}", "scan_injection",
                           phrases=list(pres)))
    return findings


# --- field sanity ------------------------------------------------------------------
def check_fields(invoice: Invoice) -> list[Finding]:
    """Required fields, sane quantities/amounts, dates, currency, provenance."""
    tool = "check_fields"
    findings: list[Finding] = []

    if not invoice.vendor:
        findings.append(_f("missing_vendor", "hard_fail", "vendor is missing; cannot identify payee", tool))
    if not invoice.invoice_number:
        findings.append(_f("missing_invoice_number", "warning",
                           "invoice number is missing; duplicate check is weaker", tool, requires_human=True))

    for i, li in enumerate(invoice.line_items, 1):
        q = li.quantity
        if q is None:
            continue
        if q < 0:
            findings.append(_f("negative_quantity", "hard_fail",
                               f"line {i} ({li.item}) has negative quantity {q:g}", tool,
                               line=i, item=li.item, quantity=q))
        elif q == 0:
            findings.append(_f("zero_quantity", "warning", f"line {i} ({li.item}) has zero quantity", tool,
                               line=i, item=li.item, quantity=q))
        elif q > MAX_QUANTITY:
            findings.append(_f("absurd_quantity", "hard_fail",
                               f"line {i} ({li.item}) quantity {q:g} exceeds sanity limit {MAX_QUANTITY}", tool,
                               line=i, item=li.item, quantity=q))
        elif q != int(q):
            findings.append(_f("fractional_quantity", "warning",
                               f"line {i} ({li.item}) has fractional quantity {q:g}", tool,
                               line=i, item=li.item, quantity=q))
        if li.unit_price is not None and li.unit_price < 0:
            findings.append(_f("negative_price", "hard_fail", f"line {i} ({li.item}) has a negative price", tool,
                               line=i, item=li.item))

    if invoice.total is not None and invoice.total <= 0:
        findings.append(_f("non_positive_total", "hard_fail",
                           f"total is {_money(invoice.total)}; nothing payable", tool,
                           total=invoice.total))

    # Dates: past due dates are NOT rejected (samples are dated early 2026).
    for issue in invoice.parse_issues:
        findings.append(_f("unparseable_field", "warning", f"{issue} (not a real date; not guessed)", tool,
                           field=issue.split()[0].replace("_", " "), raw=issue.split(": ", 1)[-1].strip("'\"")))
    due_issue = any(i.startswith("due_date") for i in invoice.parse_issues)
    if invoice.due_date is None and not due_issue:
        findings.append(_f("missing_due_date", "warning", "due date is missing or not a real date", tool))
    if invoice.invoice_date is None:
        findings.append(_f("missing_invoice_date", "warning", "invoice date is missing or unreadable", tool))
    if invoice.due_date and invoice.invoice_date and invoice.due_date < invoice.invoice_date:
        findings.append(_f("due_before_invoice_date", "warning",
                           f"due date {invoice.due_date} is before invoice date {invoice.invoice_date}",
                           tool, requires_human=True, due=str(invoice.due_date), invoice_date=str(invoice.invoice_date)))

    currency = (invoice.currency or "").upper()
    if not currency:
        findings.append(_f("currency_assumed", "info", "no currency stated; assumed USD", tool))
    elif currency != "USD":
        findings.append(_f("foreign_currency", "warning",
                           f"invoice is in {currency}; payments are USD-only, needs FX review",
                           tool, requires_human=True, currency=currency))

    if invoice.revision:
        findings.append(_f("revised_invoice", "warning",
                           f"invoice is marked as revision {invoice.revision!r}; confirm it supersedes the original",
                           tool, requires_human=True, revision=invoice.revision))
    if invoice.ocr_repairs:
        findings.append(_f("ocr_repaired", "warning",
                           f"OCR errors were auto-corrected ({'; '.join(invoice.ocr_repairs)}); "
                           "a person should confirm the figures", tool, requires_human=True,
                           repairs=list(invoice.ocr_repairs)))

    if invoice.total is not None and invoice.total > HIGH_VALUE_THRESHOLD:
        findings.append(_f("high_value", "info",
                           f"total {_money(invoice.total)} exceeds {_money(HIGH_VALUE_THRESHOLD)}; "
                           "a second reviewer (the Critic) checks it; with no cautions it can still be paid", tool,
                           total=invoice.total))
    return findings


# --- vendor_history (Critic-only lookup) -------------------------------------------
def vendor_history(db: Database, vendor: str | None) -> dict:
    """What the payment ledger knows about this vendor. Only the Critic gets this tool."""
    rows = [r for r in db.ledger_rows() if vendor and (r["vendor"] or "").lower() == vendor.lower()]
    by_status: dict[str, int] = defaultdict(int)
    for r in rows:
        by_status[r["status"]] += 1
    return {
        "vendor": vendor,
        "invoices_on_record": len(rows),
        "paid": by_status.get("paid", 0),
        "rejected": by_status.get("rejected", 0),
        "pending_review": by_status.get("pending_review", 0),
        "total_paid": round(sum(r["total"] or 0 for r in rows if r["status"] == "paid"), 2),
        "recent": [{"invoice_number": r["invoice_number"], "status": r["status"], "total": r["total"],
                    "reasons": (r["reasons"] or "")[:160]} for r in rows[-5:]],
        "note": "An empty history is normal in this prototype (fresh ledgers) and is not by itself a risk.",
    }


# --- the mandatory set --------------------------------------------------------------
MANDATORY_CHECKS = ("check_duplicate", "check_fields", "lookup_inventory", "check_totals", "scan_injection")


def run_mandatory_checks(db: Database, invoice: Invoice, text: str,
                         hidden_chars_removed: int = 0) -> list[Finding]:
    """Run every deterministic check. Not optional, not model-controlled."""
    return [
        *check_duplicate(db, invoice.vendor, invoice.invoice_number, invoice.content_hash(), invoice.total),
        *check_fields(invoice),
        *check_inventory(db, invoice),
        *check_totals(invoice),
        *check_text_risks(text, hidden_chars_removed),
    ]
