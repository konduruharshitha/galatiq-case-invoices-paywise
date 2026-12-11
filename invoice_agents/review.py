"""Human-in-the-loop actions on the review queue (used by the UI)."""
from __future__ import annotations

from dataclasses import dataclass

from .agents.payment import mock_payment
from .db import Database
from .models import Invoice
from .plain import person_note


class ReviewError(Exception):
    pass


@dataclass
class AmountDue:
    """What approving a held invoice would actually pay."""

    amount: float            # amount that would be paid now (never more than what is still owed)
    invoice_total: float
    already_paid: float      # paid earlier for the same vendor + invoice number (e.g. the original of a revision)
    currency: str

    @property
    def explanation(self) -> str:
        cur = "" if self.currency == "USD" else f" {self.currency}"
        if self.already_paid:
            return (f"{self.amount:,.2f}{cur}: the difference between this invoice ({self.invoice_total:,.2f}) "
                    f"and the {self.already_paid:,.2f} already paid for the original")
        return f"{self.amount:,.2f}{cur}: the full invoice total"


def _item(db: Database, review_id: int) -> dict:
    item = next((r for r in db.review_items(status=None) if r["id"] == review_id), None)
    if item is None:
        raise ReviewError(f"review item {review_id} not found")
    return item


def amount_due(db: Database, item: dict) -> AmountDue | None:
    """Amount approval would pay, net of anything already paid for this vendor + invoice number."""
    if not item.get("invoice_json"):
        return None
    inv = Invoice.model_validate_json(item["invoice_json"])
    if inv.total is None:
        return None
    paid = 0.0
    if inv.invoice_number and inv.vendor:
        paid = round(sum(r["total"] or 0 for r in db.find_by_vendor_number(inv.vendor, inv.invoice_number)
                         if r["status"] == "paid"), 2)
    return AmountDue(amount=round(inv.total - paid, 2), invoice_total=inv.total, already_paid=paid,
                     currency=(inv.currency or "USD").upper())


def approve_and_pay(db: Database, review_id: int, reviewer_note: str = "") -> dict:
    """A person signs off: pay only what is still owed, record it, close the item.

    If the original of a revised invoice was already paid, only the difference
    is paid. If nothing is left to pay, nothing is paid.
    """
    item = _item(db, review_id)
    if item["status"] != "open":
        raise ReviewError(f"review item {review_id} is already {item['status']}")
    if not item["invoice_json"]:
        raise ReviewError("no extracted invoice to pay; enter it manually")
    inv = Invoice.model_validate_json(item["invoice_json"])
    due = amount_due(db, item)
    if not inv.vendor or due is None or due.invoice_total <= 0:
        raise ReviewError("invoice has no payee or no positive amount")
    if due.amount <= 0:
        raise ReviewError(f"{inv.invoice_number} is already paid in full "
                          f"({due.already_paid:,.2f} paid); nothing left to pay")

    result = mock_payment(inv.vendor, due.amount)
    note = f"human approved: {reviewer_note}".strip(": ")
    if due.already_paid:
        note += f" | paid difference {due.amount:,.2f} (total {due.invoice_total:,.2f}, already paid {due.already_paid:,.2f})"
    plain = person_note(True, reviewer_note, due.amount, due.invoice_total, due.already_paid, due.currency)
    pending = db.ledger_row(item.get("ledger_id"))
    if pending and pending["status"] == "pending_review":   # the held row becomes the payment
        db.update_ledger_status(pending["id"], "paid", "approve", note, total=due.amount)
        db.set_plain_note(pending["id"], plain)
    else:
        db.write_ledger(invoice_number=inv.invoice_number, vendor=inv.vendor, total=due.amount, status="paid",
                        decision="approve", reasons=note, source_file=inv.source_file or "",
                        content_hash=inv.content_hash(), plain_note=plain, currency=due.currency)
    db.resolve_review(review_id, "approved", note)
    return {**result, "amount": due.amount}


def reject_item(db: Database, review_id: int, reviewer_note: str) -> None:
    item = _item(db, review_id)
    if item["status"] != "open":
        raise ReviewError(f"review item {review_id} is not open")
    if not reviewer_note or not reviewer_note.strip():
        raise ReviewError("a note is required to reject an invoice")
    note = f"human rejected: {reviewer_note.strip()}"
    plain = person_note(False, reviewer_note)
    pending = db.ledger_row(item.get("ledger_id"))
    if pending and pending["status"] == "pending_review":
        db.update_ledger_status(pending["id"], "rejected", "reject", note)
        db.set_plain_note(pending["id"], plain)
    else:
        db.write_ledger(invoice_number=item["invoice_number"], vendor=item["vendor"], total=item["total"],
                        status="rejected", decision="reject", reasons=note, source_file=item["source_file"] or "",
                        plain_note=plain, currency=item.get("currency"))
    db.resolve_review(review_id, "rejected", note)
