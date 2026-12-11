"""Deterministic parsers for machine-readable formats (JSON, XML, CSV). No LLM."""
from __future__ import annotations

import csv
import io
import json
import xml.etree.ElementTree as ET

from ..models import Invoice, LineItem
from ..normalize import (
    clean_str, normalize_invoice_number, normalize_item, parse_date, parse_money,
)


def _line(item, quantity, unit_price, amount=None, note=None) -> LineItem:
    name, paren_note = normalize_item(str(item or ""))
    return LineItem(
        item=name,
        quantity=parse_money(quantity),
        unit_price=parse_money(unit_price),
        amount=parse_money(amount),
        note=clean_str(note) or paren_note,
    )


# --- JSON --------------------------------------------------------------------
def parse_json(text: str, source_file: str) -> Invoice:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("JSON invoice must be an object")
    vendor = data.get("vendor")
    if isinstance(vendor, dict):
        vendor = vendor.get("name")
    issues = []
    due_raw = data.get("due_date")
    due = parse_date(due_raw)
    if due_raw and not due:
        issues.append(f"due_date unparseable: {due_raw!r}")
    return Invoice(
        invoice_number=normalize_invoice_number(data.get("invoice_number")),
        vendor=clean_str(vendor),
        invoice_date=parse_date(data.get("date") or data.get("invoice_date")),
        due_date=due,
        currency=clean_str(data.get("currency")),
        line_items=[
            _line(li.get("item"), li.get("quantity"), li.get("unit_price"), li.get("amount"), li.get("note"))
            for li in data.get("line_items") or []
        ],
        subtotal=parse_money(data.get("subtotal")),
        tax=parse_money(data.get("tax_amount", data.get("tax"))),
        shipping=parse_money(data.get("shipping")),
        total=parse_money(data.get("total")),
        payment_terms=clean_str(data.get("payment_terms")),
        notes=clean_str(data.get("notes")),
        revision=clean_str(data.get("revision")),
        source_file=source_file,
        parse_issues=issues,
    )


# --- XML ---------------------------------------------------------------------
def parse_xml(text: str, source_file: str) -> Invoice:
    root = ET.fromstring(text)

    def find(*paths):
        for p in paths:
            el = root.find(p)
            if el is not None and el.text and el.text.strip():
                return el.text.strip()
        return None

    items = [
        _line(el.findtext("name") or el.findtext("item"), el.findtext("quantity"),
              el.findtext("unit_price"), el.findtext("amount"))
        for el in root.iter("item")
        if len(el)  # <item> with children, not a bare <item>Name</item>
    ]
    return Invoice(
        invoice_number=normalize_invoice_number(find("header/invoice_number", "invoice_number")),
        vendor=clean_str(find("header/vendor", "vendor", "header/vendor/name")),
        invoice_date=parse_date(find("header/date", "date")),
        due_date=parse_date(find("header/due_date", "due_date")),
        currency=find("header/currency", "currency"),
        line_items=items,
        subtotal=parse_money(find("totals/subtotal", "subtotal")),
        tax=parse_money(find("totals/tax_amount", "totals/tax", "tax_amount")),
        shipping=parse_money(find("totals/shipping", "shipping")),
        total=parse_money(find("totals/total", "total")),
        payment_terms=find("payment_terms", "header/payment_terms"),
        notes=find("notes"),
        source_file=source_file,
    )


# --- CSV ---------------------------------------------------------------------
def parse_csv(text: str, source_file: str) -> Invoice:
    """Two layouts: `field,value` pairs (1006) or one row per line item (1007/1015)."""
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("empty CSV")
    header = [h.strip().lower() for h in rows[0]]
    if header[:2] == ["field", "value"]:
        return _parse_csv_pairs(rows[1:], source_file)
    return _parse_csv_rows(header, rows[1:], source_file)


def _parse_csv_pairs(rows: list[list[str]], source_file: str) -> Invoice:
    fields: dict[str, str] = {}
    items: list[dict] = []
    for row in rows:
        key = row[0].strip().lower()
        val = row[1].strip() if len(row) > 1 else ""
        if key == "item":
            items.append({"item": val})
        elif key in ("quantity", "qty", "unit_price", "amount") and items:
            items[-1][key] = val
        else:
            fields[key] = val
    return Invoice(
        invoice_number=normalize_invoice_number(fields.get("invoice_number")),
        vendor=clean_str(fields.get("vendor")),
        invoice_date=parse_date(fields.get("date") or fields.get("invoice_date")),
        due_date=parse_date(fields.get("due_date")),
        currency=clean_str(fields.get("currency")),
        line_items=[_line(i["item"], i.get("quantity", i.get("qty")), i.get("unit_price"), i.get("amount"))
                    for i in items],
        subtotal=parse_money(fields.get("subtotal")),
        tax=parse_money(fields.get("tax")),
        shipping=parse_money(fields.get("shipping")),
        total=parse_money(fields.get("total")),
        payment_terms=clean_str(fields.get("payment_terms")),
        notes=clean_str(fields.get("notes")),
        source_file=source_file,
    )


_COLS = {
    "invoice_number": ("invoice number", "invoice_number", "invoice"),
    "vendor": ("vendor",),
    "date": ("date", "invoice date"),
    "due_date": ("due date", "due_date"),
    "item": ("item", "description"),
    "qty": ("qty", "quantity"),
    "unit_price": ("unit price", "unit_price", "price"),
    "amount": ("line total", "amount", "total"),
}


def _parse_csv_rows(header: list[str], rows: list[list[str]], source_file: str) -> Invoice:
    idx = {k: next((header.index(a) for a in aliases if a in header), None) for k, aliases in _COLS.items()}

    def get(row, key):
        i = idx[key]
        return row[i].strip() if i is not None and i < len(row) else ""

    meta: dict[str, str] = {}
    items: list[LineItem] = []
    totals: dict[str, float | None] = {}
    for row in rows:
        if get(row, "item"):
            for k in ("invoice_number", "vendor", "date", "due_date"):
                meta.setdefault(k, get(row, k))
            items.append(_line(get(row, "item"), get(row, "qty"), get(row, "unit_price"), get(row, "amount")))
            continue
        # Summary rows: a label like "Subtotal:" followed by a value somewhere after it.
        cells = [c.strip() for c in row]
        for i, c in enumerate(cells):
            label = c.lower().rstrip(":")
            value = next((v for v in cells[i + 1:] if v), None)
            if label.startswith("subtotal"):
                totals["subtotal"] = parse_money(value)
            elif label.startswith("tax"):
                totals["tax"] = parse_money(value)
            elif label.startswith("shipping"):
                totals["shipping"] = parse_money(value)
            elif label.startswith("total") or label.startswith("grand total"):
                totals["total"] = parse_money(value)
    return Invoice(
        invoice_number=normalize_invoice_number(meta.get("invoice_number")),
        vendor=clean_str(meta.get("vendor")),
        invoice_date=parse_date(meta.get("date")),
        due_date=parse_date(meta.get("due_date")),
        line_items=items,
        subtotal=totals.get("subtotal"),
        tax=totals.get("tax"),
        shipping=totals.get("shipping"),
        total=totals.get("total"),
        source_file=source_file,
    )
