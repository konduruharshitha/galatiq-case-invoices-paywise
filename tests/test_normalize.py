from datetime import date

import pytest

from invoice_agents.normalize import (
    normalize_invoice_number, normalize_item, parse_date, parse_money, repair_ocr,
)


@pytest.mark.parametrize("raw,expected", [
    ("Widget A", ("WidgetA", None)),
    ("Gadget X", ("GadgetX", None)),
    ("widgetb", ("WidgetB", None)),
    ("WidgetA (rush order)", ("WidgetA", "rush order")),
    ("- SuperGizmo", ("SuperGizmo", None)),
    ("mega sprocket", ("MegaSprocket", None)),
])
def test_normalize_item(raw, expected):
    assert normalize_item(raw) == expected


def test_repair_ocr_fixes_digits_only():
    text, repairs = repair_ocr("DATE: 26-Jan-2O26 total $3,500.O0 Gadgets Co. TO: PO-2026")
    assert "26-Jan-2026" in text and "$3,500.00" in text
    assert "Co." in text and "TO:" in text and "PO-2026" in text  # words untouched
    assert repairs == ["26-Jan-2O26 -> 26-Jan-2026", "$3,500.O0 -> $3,500.00"]


@pytest.mark.parametrize("raw,expected", [
    ("$1,000.00", 1000.0), ("-250", -250.0), ("$3,500.O0", 3500.0), ("750", 750.0),
    ("", None), (None, None), ("n/a", None), (12, 12.0),
])
def test_parse_money(raw, expected):
    assert parse_money(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("2026-01-15", date(2026, 1, 15)),
    ("Jan 30 2026", date(2026, 1, 30)),
    ("January 27, 2026", date(2026, 1, 27)),
    ("26-Jan-2O26", date(2026, 1, 26)),
    ("01/28/2026", date(2026, 1, 28)),
    ("yesterday", None),
    ("ASAP", None),
    ("", None),
])
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("1002", "INV-1002"), ("INV 1012", "INV-1012"), ("#INV-1010", "INV-1010"),
    ("INV-1001", "INV-1001"), ("PO-77A", "PO-77A"), ("", None), (None, None),
])
def test_normalize_invoice_number(raw, expected):
    assert normalize_invoice_number(raw) == expected
