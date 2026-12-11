"""Rule-based extraction for free-text invoices (TXT and PDF text).

This is the offline fallback for the ingestion agent, and the benchmark the
LLM output is cross-checked against. It handles typo'd labels ("Vndr",
"Itms"), email bodies, several label/value pairs on one line (PDF layout) and
OCR letter-for-digit errors. Anything it cannot read stays null.
"""
from __future__ import annotations

import re

from ..models import Invoice, LineItem
from ..normalize import (
    clean_str, normalize_invoice_number, normalize_item, parse_date, parse_money, repair_ocr,
)

_I = re.IGNORECASE

# Field label patterns, matched against the text before the first colon.
_LABELS: dict[str, re.Pattern] = {
    "invoice_number": re.compile(r"invoice\s*(?:number|no\.?|#)?|inv\s*(?:no\.?|#|number)", _I),
    "vendor": re.compile(r"vendor|vndr|supplier|seller", _I),
    "from": re.compile(r"from", _I),
    "invoice_date": re.compile(r"(?:invoice\s*)?(?:date|dt)", _I),
    "due_date": re.compile(r"due(?:\s*(?:date|dt))?", _I),
    "subtotal": re.compile(r"sub\s*-?\s*total", _I),
    "tax": re.compile(r"(?:sales\s*)?tax(?:\s*\([^)]*\))?|vat(?:\s*\([^)]*\))?", _I),
    "shipping": re.compile(r"shipping|freight|delivery", _I),
    "total": re.compile(r"total(?:\s*amount)?|grand\s*total|amt|amount\s*due|balance\s*due", _I),
    "payment_terms": re.compile(r"(?:payment|pymnt|pmt)?\s*terms", _I),
    "notes": re.compile(r"notes?|memo", _I),
}

# Split "Invoice: INV-1013 Date: 2026-01-24" into two logical lines.
_SPLIT = re.compile(
    r"(?<!due)(?<=\S)[ \t]+(?=(?:invoice|vendor|date|due(?:\s+date)?)\s*:)", _I
)
_LABEL_LINE = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z #.()%0-9-]*?)\s*:\s*(?P<value>.*?)\s*$")
_HEADER_NUMBER = re.compile(r"^\s*invoice\s*#\s*(?P<value>[A-Z0-9-]+)\s*$", _I)

_NUM = r"-?[\d,]+(?:\.\d+)?"
# "WidgetA qty: 10 unit price: $250.00" / "GadgetX qty 20 @ $750 ea" / "- SuperGizmo x12 $400.00 each"
_ITEM_KV = re.compile(
    rf"^\s*[-*•]?\s*(?P<item>[A-Za-z][\w ()\-]*?)\s+(?:qty\s*:?\s*|x(?=\d))(?P<qty>{_NUM})"
    rf"\s+(?:unit\s*price\s*:?\s*|@\s*)?\$?(?P<price>{_NUM})", _I,
)
# Table row: "WidgetA (rush order)   4   $300.00   $1,200.00   [note]"
_ITEM_ROW = re.compile(
    rf"^\s*[-*•]?\s*(?P<item>[A-Za-z][\w ()\-]*?)\s+(?P<qty>-?\d+)\s+\$(?P<price>{_NUM})"
    rf"(?:\s+\$(?P<amount>{_NUM}))?(?:\s+(?P<note>[A-Za-z].*?))?\s*$", _I,
)


def _logical_lines(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        out.extend(p for p in _SPLIT.split(line) if p is not None)
    return out


def _match_label(label: str) -> str | None:
    label = re.sub(r"\s+", " ", label.strip())
    for field, pat in _LABELS.items():
        if pat.fullmatch(label):
            return field
    return None


def _parse_item(line: str) -> LineItem | None:
    m = _ITEM_KV.match(line) or _ITEM_ROW.match(line)
    if not m:
        return None
    name, paren_note = normalize_item(m.group("item"))
    gd = m.groupdict()
    return LineItem(
        item=name,
        quantity=parse_money(gd["qty"]),
        unit_price=parse_money(gd["price"]),
        amount=parse_money(gd.get("amount")),
        note=clean_str(gd.get("note")) or paren_note,
    )


def parse_text_rules(text: str, source_file: str | None = None) -> Invoice:
    text, repairs = repair_ocr(text)
    fields: dict[str, str] = {}
    items: list[LineItem] = []
    notes: list[str] = []
    in_notes = False

    for line in _logical_lines(text):
        if not line.strip():
            in_notes = False
            continue
        item = _parse_item(line)
        if item:
            items.append(item)
            in_notes = False
            continue
        m = _LABEL_LINE.match(line)
        field = _match_label(m.group("label")) if m else None
        if field:
            in_notes = field == "notes"
            value = m.group("value")
            if field == "notes":
                notes.append(value)
            elif value and field not in fields:
                if field == "from" and "@" in value:
                    continue  # email header, not the vendor
                fields[field] = value
            continue
        if in_notes and not m:
            notes.append(line.strip())
            continue
        hm = _HEADER_NUMBER.match(line)
        if hm and "invoice_number" not in fields:
            fields["invoice_number"] = hm.group("value")

    issues: list[str] = []
    dates = {}
    for key in ("invoice_date", "due_date"):
        raw = fields.get(key)
        dates[key] = parse_date(raw)
        if raw and dates[key] is None:
            issues.append(f"{key} unparseable: {raw!r}")

    if "€" in text or re.search(r"\bEUR\b", text):
        currency = "EUR"
    elif "$" in text or re.search(r"\bUSD\b", text):
        currency = "USD"
    else:
        currency = None

    return Invoice(
        invoice_number=normalize_invoice_number(fields.get("invoice_number")),
        vendor=clean_str(fields.get("vendor") or fields.get("from")),
        invoice_date=dates["invoice_date"],
        due_date=dates["due_date"],
        currency=currency,
        line_items=items,
        subtotal=parse_money(fields.get("subtotal")),
        tax=parse_money(fields.get("tax")),
        shipping=parse_money(fields.get("shipping")),
        total=parse_money(fields.get("total")),
        payment_terms=clean_str(fields.get("payment_terms")),
        notes=clean_str(" ".join(notes)),
        source_file=source_file,
        extraction_method="rules",
        ocr_repairs=repairs,
        parse_issues=issues,
    )
