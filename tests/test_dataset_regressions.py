from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from agents.ingestion_agent import (
    RawInvoice, RawInvoiceItem, normalize_date, normalize_invoice,
    normalize_tax_rate,
)
from agents.validation_agent import validation_node
from database.setup_db import initialize_database
from tools.document_reader import read_document
from tools.payment_tools import financial_fingerprint

INVOICE_DIR = Path(__file__).resolve().parents[1] / "data" / "invoices"


@pytest.mark.parametrize("raw,expected", [
    ("01/28/2026", date(2026, 1, 28)),
    ("02/28/2026", date(2026, 2, 28)),
    ("28/02/2026", date(2026, 2, 28)),
])
def test_unambiguous_slash_dates(raw, expected):
    issues, corrections = [], []
    assert normalize_date(raw, "due_date", issues, corrections) == expected
    assert not issues
    assert corrections[0].normalized == expected.isoformat()


def test_ambiguous_slash_date_requires_review():
    issues, corrections = [], []
    assert normalize_date("03/04/2026", "due_date", issues, corrections) is None
    assert any(i.code == "UNRESOLVED_DATE" for i in issues)


@pytest.mark.parametrize("raw", ["5", "5%", "0.05"])
def test_explicit_percent_normalization(raw):
    issues, corrections = [], []
    assert normalize_tax_rate(raw, "Tax (5%): $475.00", issues, corrections) == Decimal("0.05")
    assert not issues


def test_unlabeled_rate_not_silently_divided():
    issues, corrections = [], []
    assert normalize_tax_rate("5", "Tax: $475.00", issues, corrections) == Decimal("5")


def test_conflicting_rate_requires_review():
    issues, corrections = [], []
    assert normalize_tax_rate("7", "Tax (5%): $475.00", issues, corrections) == Decimal("7")
    assert any(i.code == "TAX_RATE_SOURCE_CONFLICT" for i in issues)


def test_multiple_tax_labels_require_review():
    issues, corrections = [], []
    normalize_tax_rate("5", "Tax (5%): 10\nTax (7%): 14", issues, corrections)
    assert any(i.code == "AMBIGUOUS_TAX_RATE" for i in issues)


@pytest.mark.parametrize("name,source", [
    ("WidgetA (XL)", "WidgetA (XL) 4 $300 1200"),
    ("WidgetA (rush order)", "WidgetA 4 $300 1200"),
    ("WidgetA (rush order)", "WidgetA (rush order) 5 $300 1500"),
])
def test_unverified_product_variant_is_not_mapped(name, source):
    raw = RawInvoice(items=[RawInvoiceItem(item_name=name, quantity="4", unit_price="300")])
    assert normalize_invoice(raw, source, "txt").invoice.items[0].item_name == name


def items(rows):
    return [RawInvoiceItem(item_name=n, quantity=str(q), unit_price=str(p)) for n, q, p in rows]


def validate_fixture(filename, raw, tmp_path):
    document = read_document(INVOICE_DIR / filename)
    extraction = normalize_invoice(raw, document.text, document.format)
    db_path = tmp_path / "inventory.db"
    initialize_database(db_path)
    result = validation_node({"extraction": extraction, "raw_text": document.text},
                             db_path=db_path, as_of=date(2026, 12, 5))["validation"]
    return extraction, result


def test_1007_slash_dates_and_financial_mismatch(tmp_path):
    raw = RawInvoice(invoice_id="INV-1007", vendor="MegaWidgets Corp",
        invoice_date="01/28/2026", due_date="02/28/2026", subtotal="14750",
        tax_rate="6", tax_amount="885", amount="15525",
        items=items([("WidgetA",20,250),("WidgetB",15,500),("GadgetX",3,750)]))
    extraction, validation = validate_fixture("invoice_1007.csv", raw, tmp_path)
    assert extraction.invoice.due_date == date(2026, 2, 28)
    assert extraction.invoice.tax_rate == Decimal("0.06")
    assert validation.total_difference == Decimal("-110")
    codes = {i.code for i in validation.issues}
    assert {"TOTAL_MISMATCH", "INSUFFICIENT_STOCK"} <= codes
    assert "INVALID_TAX_RATE" not in codes and "UNRESOLVED_DATE" not in codes
    assert not validation.passed


def test_1010_rush_order_aggregates_inventory(tmp_path):
    raw = RawInvoice(invoice_id="INV-1010", vendor="Consolidated Materials Group",
        invoice_date="January 27, 2026", due_date="February 26, 2026",
        subtotal="6700", tax_amount="335", shipping="150", amount="7185",
        items=items([("WidgetA",8,250),("WidgetB",4,500),("GadgetX",2,750),("WidgetA (rush order)",4,300)]))
    extraction, validation = validate_fixture("invoice_1010.txt", raw, tmp_path)
    assert len(extraction.invoice.items) == 4
    rush = extraction.invoice.items[-1]
    assert rush.item_name == "WidgetA" and rush.raw_item_name == "WidgetA (rush order)"
    assert rush.note == "rush order"
    assert next(i for i in validation.inventory_checks if i.item_name == "WidgetA").requested_quantity == 12
    assert validation.passed and validation.total_difference == 0


def messy_invoice():
    return RawInvoice(invoice_id="INV 1012", vendor="QuickShip Distributers",
        invoice_date="26-Jan-2O26", due_date="25-Feb-2026", subtotal="9500",
        tax_rate="5", tax_amount="475", amount="9975",
        items=items([("Widget A",12,250),("WidgetB",7,500),("Gadget X",4,750)]))


@pytest.mark.parametrize("filename", ["invoice_1012.pdf", "invoice_1012.txt"])
def test_1012_percentage_and_ocr_normalization(filename, tmp_path):
    raw = messy_invoice()
    raw.items[1].line_total = "$3,500.O0"
    extraction, validation = validate_fixture(filename, raw, tmp_path)
    assert extraction.invoice.tax_rate == Decimal("0.05")
    assert extraction.invoice.items[1].line_total == Decimal("3500")
    assert validation.passed and validation.total_difference == 0


def test_1012_cross_format_fingerprint(tmp_path):
    pdf, pdf_validation = validate_fixture("invoice_1012.pdf", messy_invoice(), tmp_path)
    txt, txt_validation = validate_fixture("invoice_1012.txt", messy_invoice(), tmp_path)
    assert pdf_validation.passed and txt_validation.passed
    assert financial_fingerprint(pdf.invoice) == financial_fingerprint(txt.invoice)


def test_1013_pdf_recovers_financial_mismatch(tmp_path):
    raw = RawInvoice(invoice_id="INV-1013", vendor="Atlas Industrial Supply",
        invoice_date="2026-01-24", due_date="2026-03-24", subtotal="21040",
        tax_rate="7", tax_amount="1472.80", amount="22562.80",
        items=items([("WidgetA",15,250),("WidgetB",10,500),("GadgetX",5,750),
                     ("WidgetA",5,240),("WidgetB",8,480),("GadgetX",3,750),
                     ("WidgetA",2,250),("GadgetX",1,750)]))
    extraction, validation = validate_fixture("invoice_1013.pdf", raw, tmp_path)
    assert extraction.invoice.tax_rate == Decimal("0.07")
    assert validation.expected_total == Decimal("22512.80")
    assert validation.total_difference == Decimal("50")
    assert {"TOTAL_MISMATCH", "INSUFFICIENT_STOCK"} <= {i.code for i in validation.issues}
    assert not validation.passed
