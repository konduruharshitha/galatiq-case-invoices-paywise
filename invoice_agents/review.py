"""Human-in-the-loop actions on the review queue (used by the UI)."""
from __future__ import annotations

from .agents.payment import mock_payment
from .db import Database
from .models import Invoice


class ReviewError(Exception):
    pass


def approve_and_pay(db: Database, review_id: int, reviewer_note: str = "") -> dict:
    """A person signs off: pay once (idempotent), record it, close the item."""
    item = next((r for r in db.review_items(status=None) if r["id"] == review_id), None)
    if item is None:
        raise ReviewError(f"review item {review_id} not found")
    if item["status"] != "open":
        raise ReviewError(f"review item {review_id} is already {item['status']}")
    if not item["invoice_json"]:
        raise ReviewError("no extracted invoice to pay; enter it manually")
    inv = Invoice.model_validate_json(item["invoice_json"])
    if not inv.vendor or inv.total is None or inv.total <= 0:
        raise ReviewError("invoice has no payee or no positive amount")
    if inv.invoice_number and db.is_paid(inv.vendor, inv.invoice_number):
        raise ReviewError(f"{inv.invoice_number} is already paid; refusing to pay twice")

    result = mock_payment(inv.vendor, inv.total)
    note = f"human approved: {reviewer_note}".strip(": ")
    db.write_ledger(invoice_number=inv.invoice_number, vendor=inv.vendor, total=inv.total, status="paid",
                    decision="approve", reasons=note, source_file=inv.source_file or "",
                    content_hash=inv.content_hash())
    db.resolve_review(review_id, "approved", note)
    return result


def reject_item(db: Database, review_id: int, reviewer_note: str = "") -> None:
    item = next((r for r in db.review_items(status=None) if r["id"] == review_id), None)
    if item is None or item["status"] != "open":
        raise ReviewError(f"review item {review_id} is not open")
    note = f"human rejected: {reviewer_note}".strip(": ")
    db.write_ledger(invoice_number=item["invoice_number"], vendor=item["vendor"], total=item["total"],
                    status="rejected", decision="reject", reasons=note, source_file=item["source_file"] or "")
    db.resolve_review(review_id, "rejected", note)
