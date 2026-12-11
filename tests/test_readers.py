"""Layer 2: every sample file parses (offline, no LLM) to the expected fields."""
from datetime import date

import pytest

from invoice_agents.readers import ReaderError, read_invoice_offline
from tests.conftest import INVOICE_DIR

# file -> (invoice_number, vendor, total, currency, due_date, [(item, qty), ...])
EXPECTED = {
    "invoice_1001.txt": ("INV-1001", "Widgets Inc.", 5000.0, "USD", date(2026, 2, 1),
                         [("WidgetA", 10), ("WidgetB", 5)]),
    "invoice_1002.txt": ("INV-1002", "Gadgets Co.", 15000.0, "USD", date(2026, 1, 30), [("GadgetX", 20)]),
    "invoice_1003.txt": ("INV-1003", "Fraudster LLC", 100000.0, "USD", None, [("FakeItem", 100)]),
    "invoice_1004.json": ("INV-1004", "Precision Parts Ltd.", 1890.0, "USD", date(2026, 2, 22),
                          [("WidgetA", 3), ("WidgetB", 2)]),
    "invoice_1004_revised.json": ("INV-1004", "Precision Parts Ltd.", 5940.0, "USD", date(2026, 2, 22),
                                  [("WidgetA", 3), ("WidgetB", 2), ("GadgetX", 5)]),
    "invoice_1005.json": ("INV-1005", "Global Supply Chain Partners", 15225.0, "USD", date(2026, 3, 18),
                          [("WidgetA", 14), ("GadgetX", 8), ("WidgetB", 10)]),
    "invoice_1006.csv": ("INV-1006", "Acme Industrial Supplies", 2750.0, None, date(2026, 2, 10),
                         [("WidgetA", 5), ("WidgetB", 3)]),
    "invoice_1007.csv": ("INV-1007", "MegaWidgets Corp", 15525.0, None, date(2026, 2, 28),
                         [("WidgetA", 20), ("WidgetB", 15), ("GadgetX", 3)]),
    "invoice_1008.txt": ("INV-1008", "NoProd Industries", 9900.0, "USD", date(2026, 1, 20),
                         [("SuperGizmo", 12), ("MegaSprocket", 6)]),
    "invoice_1009.json": ("INV-1009", None, -250.0, "USD", None, [("WidgetA", -5), ("WidgetB", 2)]),
    "invoice_1010.txt": ("INV-1010", "Consolidated Materials Group", 7185.0, "USD", date(2026, 2, 26),
                         [("WidgetA", 8), ("WidgetB", 4), ("GadgetX", 2), ("WidgetA", 4)]),
    "invoice_1011.txt": ("INV-1011", "Summit Manufacturing Co.", 3000.0, "USD", date(2026, 2, 20),
                         [("WidgetA", 6), ("WidgetB", 3)]),
    "invoice_1011.pdf": ("INV-1011", "Summit Manufacturing Co.", 3000.0, "USD", date(2026, 2, 20),
                         [("WidgetA", 6), ("WidgetB", 3)]),
    "invoice_1012.txt": ("INV-1012", "QuickShip Distributers", 9975.0, "USD", date(2026, 2, 25),
                         [("WidgetA", 12), ("WidgetB", 7), ("GadgetX", 4)]),
    "invoice_1012.pdf": ("INV-1012", "QuickShip Distributers", 9975.0, "USD", date(2026, 2, 25),
                         [("WidgetA", 12), ("WidgetB", 7), ("GadgetX", 4)]),
    "invoice_1013.json": ("INV-1013", "Atlas Industrial Supply", 22562.8, "USD", date(2026, 3, 24),
                          [("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5), ("WidgetA", 5),
                           ("WidgetB", 8), ("GadgetX", 3), ("WidgetA", 2), ("GadgetX", 1)]),
    "invoice_1013.pdf": ("INV-1013", "Atlas Industrial Supply", 22562.8, "USD", date(2026, 3, 24),
                         [("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5), ("WidgetA", 5),
                          ("WidgetB", 8), ("GadgetX", 3), ("WidgetA", 2), ("GadgetX", 1)]),
    "invoice_1014.xml": ("INV-1014", "TechParts International", 4125.0, "EUR", date(2026, 2, 26),
                         [("WidgetA", 4), ("WidgetB", 6)]),
    "invoice_1015.csv": ("INV-1015", "Reliable Components Inc.", 6500.0, None, date(2026, 2, 28),
                         [("WidgetA", 10), ("WidgetB", 5), ("GadgetX", 2)]),
    "invoice_1016.json": ("INV-1016", "Widgets Inc.", 3233.0, "USD", date(2026, 2, 27),
                          [("WidgetA", 4), ("WidgetB", 2), ("WidgetC", 3)]),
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
