"""Typed data shared by every agent."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


Severity = Literal["hard_fail", "warning", "info"]


class Finding(BaseModel):
    """One result of a deterministic check.

    hard_fail -> the invoice must be rejected; the model cannot override it.
    warning   -> risk signal; blocks auto-pay above the $10K threshold.
    requires_human -> forces human review regardless of amount (EUR, revisions,
                      OCR repairs, prompt-injection text, duplicates-with-changes).
    """

    code: str
    severity: Severity
    message: str
    tool: str
    requires_human: bool = False
    details: dict = Field(default_factory=dict, description="Structured values behind the message, for plain-language display")


class LineItem(BaseModel):
    item: str = Field(description="Normalized item name, e.g. 'WidgetA'")
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = Field(default=None, description="Line total as printed; null if not shown")
    note: str | None = None


class Invoice(BaseModel):
    """One normalized invoice, whatever the source format. Missing fields stay null."""

    invoice_number: str | None = None
    vendor: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = None
    tax: float | None = None
    shipping: float | None = None
    total: float | None = None
    payment_terms: str | None = None
    notes: str | None = None
    source_file: str | None = None
    revision: str | None = None

    # Provenance: how the record was produced and what had to be fixed.
    extraction_method: Literal["structured", "rules", "llm"] = "structured"
    ocr_repairs: list[str] = Field(default_factory=list)
    parse_issues: list[str] = Field(default_factory=list)

    def content_hash(self) -> str:
        """Format-independent fingerprint used for duplicate detection.

        Only fields every format carries are included (vendor, number, total,
        line items), so the same invoice as PDF and TXT hashes identically.
        """
        lines = sorted(
            (li.item, round(li.quantity or 0, 4), round(li.unit_price or 0, 2)) for li in self.line_items
        )
        payload = {
            "vendor": (self.vendor or "").strip().lower(),
            "number": (self.invoice_number or "").strip().upper(),
            "total": round(self.total, 2) if self.total is not None else None,
            "lines": lines,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
