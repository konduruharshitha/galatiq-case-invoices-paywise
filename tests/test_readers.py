"""Layer 2: every sample file parses (offline, no LLM) to the expected fields."""
import json
from datetime import date

import pytest

from invoice_agents.readers import ReaderError, read_invoice_offline
from tests.conftest import INVOICE_DIR

# Ground truth lives in data/expected_fields.json (shared with scripts/run_evals.py).
_TRUTH = json.loads((INVOICE_DIR.parent / "expected_fields.json").read_text())
EXPECTED = {
    name: (t["invoice_number"], t["vendor"], t["total"], t["currency"],
           date.fromisoformat(t["due_date"]) if t["due_date"] else None, [tuple(x) for x in t["line_items"]])
    for name, t in _TRUTH.items()
}


def test_every_sample_has_an_expectation():
    assert {p.name for p in INVOICE_DIR.iterdir()} == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_sample_parses(name):
    number, vendor, total, currency, due, items = EXPECTED[name]
    inv = read_invoice_offline(INVOICE_DIR / name)
    assert inv.invoice_number == number
    assert inv.vendor == vendor
    assert inv.total == pytest.approx(total)
    assert inv.currency == currency
    assert inv.due_date == due
    assert [(li.item, li.quantity) for li in inv.line_items] == items


def test_messy_1002_typo_labels():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1002.txt")
    assert inv.invoice_date == date(2026, 1, 30)
    assert inv.line_items[0].unit_price == 750.0
    assert inv.payment_terms == "Net 30"


def test_messy_1003_relative_due_date_is_not_guessed():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1003.txt")
    assert inv.due_date is None
    assert any("yesterday" in issue for issue in inv.parse_issues)
    assert "URGENT" in inv.notes


def test_messy_1008_email_body_ignores_sender_address():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1008.txt")
    assert inv.vendor == "NoProd Industries"
    assert inv.invoice_date == date(2026, 1, 10)


@pytest.mark.parametrize("name", ["invoice_1012.txt", "invoice_1012.pdf"])
def test_messy_1012_ocr_repairs_are_recorded(name):
    inv = read_invoice_offline(INVOICE_DIR / name)
    assert inv.invoice_date == date(2026, 1, 26)
    assert inv.line_items[1].amount == 3500.0
    assert len(inv.ocr_repairs) == 2
    assert inv.subtotal == 9500.0 and inv.tax == 475.0


def test_1010_rush_order_note_and_shipping():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1010.txt")
    assert inv.line_items[3].note == "rush order"
    assert inv.line_items[3].unit_price == 300.0
    assert inv.shipping == 150.0 and inv.tax == 335.0 and inv.subtotal == 6700.0


def test_csv_pairs_layout_1006():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1006.csv")
    assert inv.subtotal == 2750.0 and inv.tax == 0.0 and inv.payment_terms == "Net 15"
    assert [li.unit_price for li in inv.line_items] == [250.0, 500.0]


@pytest.mark.parametrize("name,subtotal,tax", [("invoice_1007.csv", 14750.0, 885.0),
                                               ("invoice_1015.csv", 6500.0, 0.0)])
def test_csv_row_layout_totals(name, subtotal, tax):
    inv = read_invoice_offline(INVOICE_DIR / name)
    assert inv.subtotal == subtotal and inv.tax == tax
    assert all(li.amount is not None for li in inv.line_items)


def test_revision_marker_1004_revised():
    inv = read_invoice_offline(INVOICE_DIR / "invoice_1004_revised.json")
    assert inv.revision == "R1"


def test_same_invoice_two_formats_same_hash():
    pdf = read_invoice_offline(INVOICE_DIR / "invoice_1011.pdf")
    txt = read_invoice_offline(INVOICE_DIR / "invoice_1011.txt")
    assert pdf.content_hash() == txt.content_hash()
    rev = read_invoice_offline(INVOICE_DIR / "invoice_1004_revised.json")
    orig = read_invoice_offline(INVOICE_DIR / "invoice_1004.json")
    assert rev.content_hash() != orig.content_hash()


def test_corrupt_pdf_raises_reader_error(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 this is not really a pdf")
    with pytest.raises(ReaderError):
        read_invoice_offline(bad)


def test_malformed_json_raises_reader_error(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(ReaderError):
        read_invoice_offline(bad)
