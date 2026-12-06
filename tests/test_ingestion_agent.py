
from decimal import Decimal
from unittest.mock import Mock

from agents.ingestion_agent import (
    RawInvoice,
    RawInvoiceItem,
    ingestion_node,
    normalize_invoice,
    source_numbers,
)
from core.llm import LLMError


def test_normal_invoice(tmp_path):
    path = tmp_path / "invoice.txt"

    path.write_text(
        "Invoice INV-1001\n"
        "Vendor: Widgets Inc.\n"
        "Due Date: 2026-02-01\n"
        "Currency: USD\n"
        "WidgetA 10 @ 250\n"
        "Total: 2500",
        encoding="utf-8",
    )

    llm = Mock()

    llm.complete_structured.return_value = RawInvoice(
        invoice_id="INV-1001",
        vendor="Widgets Inc.",
        due_date="2026-02-01",
        currency="USD",
        amount="2500",
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="10",
                unit_price="250",
            )
        ],
    )

    state = ingestion_node(
        {"invoice_path": str(path)},
        llm=llm,
    )

    result = state["extraction"]

    assert state["status"] == "PROCESSING"
    assert len(state["document_sha256"]) == 64
    assert result.invoice.amount == Decimal("2500")
    assert result.invoice.vendor == "Widgets Inc."
    assert result.issues == []

    llm.complete_structured.assert_called_once()


def test_messy_invoice_normalization():
    raw = RawInvoice(
        invoice_id="INV 1012",
        vendor="QuickShip Distributers",
        invoice_date="26-Jan-2O26",
        due_date="2026-02-01",
        currency="USD",
        amount="$3,500.O0",
        items=[
            RawInvoiceItem(
                item_name="Widget A",
                quantity="14",
                unit_price="250",
            )
        ],
    )

    source = (
        "INV 1012\n"
        "QuickShip Distributers\n"
        "26-Jan-2O26\n"
        "2026-02-01\n"
        "USD\n"
        "Widget A 14 @ 250\n"
        "Total $3,500.O0"
    )

    result = normalize_invoice(raw, source)
    invoice = result.invoice

    assert invoice.invoice_id == "INV-1012"
    assert invoice.invoice_date.isoformat() == "2026-01-26"
    assert invoice.amount == Decimal("3500.00")
    assert invoice.items[0].item_name == "WidgetA"
    assert invoice.items[0].raw_item_name == "Widget A"

    assert len(result.corrections) >= 4


def test_negative_values_and_missing_fields():
    raw = RawInvoice(
        invoice_id="INV-1009",
        amount="-250.00",
        currency="USD",
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="-5",
                unit_price="250",
            )
        ],
    )

    result = normalize_invoice(
        raw,
        "INV-1009 USD WidgetA -5 250 Total -250.00",
    )

    invoice = result.invoice

    assert invoice.amount == Decimal("-250.00")
    assert invoice.items[0].quantity == Decimal("-5")
    assert invoice.vendor is None
    assert invoice.due_date is None

    missing_fields = {
        issue.field
        for issue in result.issues
        if issue.code == "MISSING_REQUIRED_FIELD"
    }

    assert "vendor" in missing_fields
    assert "due_date" in missing_fields


def test_repeated_line_items_are_preserved():
    raw = RawInvoice(
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="8",
                unit_price="250",
            ),
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="4",
                unit_price="300",
            ),
        ]
    )

    result = normalize_invoice(
        raw,
        "WidgetA 8 250\nWidgetA 4 300",
    )

    assert len(result.invoice.items) == 2
    assert result.invoice.items[0].quantity == 8
    assert result.invoice.items[1].quantity == 4


def test_relative_due_date_is_not_invented():
    raw = RawInvoice(
        due_date="yesterday"
    )

    result = normalize_invoice(
        raw,
        "Payment due yesterday",
    )

    assert result.invoice.due_date is None
    assert result.invoice.raw_due_date == "yesterday"

    assert any(
        issue.code == "UNRESOLVED_DATE"
        for issue in result.issues
    )


def test_currency_conflict():
    raw = RawInvoice(
        currency="USD",
        amount="4125",
    )

    result = normalize_invoice(
        raw,
        "Currency: EUR\nTotal: 4125",
    )

    assert result.invoice.currency == "EUR"

    assert any(
        issue.code == "CURRENCY_CONFLICT"
        for issue in result.issues
    )


def test_invalid_and_unverified_numbers():
    raw = RawInvoice(
        amount="9999",
        items=[
            RawInvoiceItem(
                item_name="SuperGizmo",
                quantity="unknown",
                unit_price="250",
            )
        ],
    )

    result = normalize_invoice(
        raw,
        "SuperGizmo quantity unknown price 250 Total 500",
    )

    assert result.invoice.items[0].item_name == "SuperGizmo"
    assert result.invoice.items[0].quantity is None

    codes = {
        issue.code
        for issue in result.issues
    }

    assert "INVALID_NUMERIC_FORMAT" in codes
    assert "UNVERIFIED_NUMERIC_VALUE" in codes


def test_json_source_numbers():
    numbers = source_numbers(
        '{"quantity": 5, "amount": -250.00}',
        "json",
    )

    assert Decimal("5") in numbers
    assert Decimal("-250.00") in numbers


def test_csv_source_numbers():
    numbers = source_numbers(
        "item,quantity,unit_price\nWidgetA,5,250",
        "csv",
    )

    assert Decimal("5") in numbers
    assert Decimal("250") in numbers
    assert Decimal("5250") not in numbers


def test_document_read_failure(tmp_path):
    state = ingestion_node(
        {
            "invoice_path": str(
                tmp_path / "missing.txt"
            )
        },
        llm=Mock(),
    )

    assert state["status"] == "FAILED"
    assert state["extraction"].invoice is None

    assert (
        state["extraction"].issues[0].code
        == "DOCUMENT_READ_FAILED"
    )


def test_llm_extraction_failure(tmp_path):
    path = tmp_path / "invoice.txt"

    path.write_text(
        "Invoice INV-1001",
        encoding="utf-8",
    )

    llm = Mock()

    llm.complete_structured.side_effect = LLMError(
        "Model unavailable"
    )

    state = ingestion_node(
        {"invoice_path": str(path)},
        llm=llm,
    )

    assert state["status"] == "FAILED"
    assert "document_sha256" in state

    assert (
        state["extraction"].issues[0].code
        == "LLM_EXTRACTION_FAILED"
    )


def test_model_input_limit(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        "agents.ingestion_agent.MAX_INGESTION_CHARS",
        5,
    )

    path = tmp_path / "invoice.txt"

    path.write_text(
        "Invoice INV-1001",
        encoding="utf-8",
    )

    llm = Mock()

    state = ingestion_node(
        {"invoice_path": str(path)},
        llm=llm,
    )

    assert state["status"] == "FAILED"

    assert (
        state["extraction"].issues[0].code
        == "MODEL_INPUT_LIMIT"
    )

    llm.complete_structured.assert_not_called()


def test_derived_line_totals_are_removed():
    source = (
        "Invoice: INV-1001\n"
        "Vendor: Widgets Inc.\n"
        "Due Date: 2026-02-01\n"
        "Currency: USD\n"
        "WidgetA qty: 10 unit price: $250.00\n"
        "WidgetB qty: 5 unit price: $500.00\n"
        "Subtotal: $5,000.00\n"
        "Total: $5,000.00"
    )

    raw = RawInvoice(
        invoice_id="INV-1001",
        vendor="Widgets Inc.",
        due_date="2026-02-01",
        currency="USD",
        subtotal="5000",
        amount="5000",
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="10",
                unit_price="250",
                line_total="2500",
            ),
            RawInvoiceItem(
                item_name="WidgetB",
                quantity="5",
                unit_price="500",
                line_total="2500",
            ),
        ],
    )

    result = normalize_invoice(
        raw,
        source,
        "txt",
    )

    assert result.invoice.items[0].line_total is None
    assert result.invoice.items[1].line_total is None

    assert not any(
        issue.code == "UNVERIFIED_NUMERIC_VALUE"
        for issue in result.issues
    )

    assert len(result.corrections) == 2

    assert {
        correction.field
        for correction in result.corrections
    } == {
        "items[0].line_total",
        "items[1].line_total",
    }

    assert all(
        correction.normalized == "null"
        for correction in result.corrections
    )


def test_incorrect_line_total_requires_review():
    source = (
        "Invoice INV-1001\n"
        "Vendor: Widgets Inc.\n"
        "Due Date: 2026-02-01\n"
        "Currency: USD\n"
        "WidgetA qty: 10 unit price: $250.00\n"
        "Total: $2,500.00"
    )

    raw = RawInvoice(
        invoice_id="INV-1001",
        vendor="Widgets Inc.",
        due_date="2026-02-01",
        currency="USD",
        amount="2500",
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="10",
                unit_price="250",
                line_total="9999",
            )
        ],
    )

    result = normalize_invoice(
        raw,
        source,
        "txt",
    )

    assert (
        result.invoice.items[0].line_total
        == Decimal("9999")
    )

    assert any(
        issue.code == "UNVERIFIED_NUMERIC_VALUE"
        and issue.field == "items[0].line_total"
        and issue.severity == "REVIEW"
        for issue in result.issues
    )

    assert not any(
        correction.field == "items[0].line_total"
        and correction.normalized == "null"
        for correction in result.corrections
    )


def test_explicit_line_total_is_preserved():
    source = (
        "Invoice INV-1001\n"
        "Vendor: Widgets Inc.\n"
        "Due Date: 2026-02-01\n"
        "Currency: USD\n"
        "WidgetA qty: 10 unit price: $250.00 "
        "Amount: $2,500.00\n"
        "Total: $2,500.00"
    )

    raw = RawInvoice(
        invoice_id="INV-1001",
        vendor="Widgets Inc.",
        due_date="2026-02-01",
        currency="USD",
        amount="2500",
        items=[
            RawInvoiceItem(
                item_name="WidgetA",
                quantity="10",
                unit_price="250",
                line_total="2500",
            )
        ],
    )

    result = normalize_invoice(
        raw,
        source,
        "txt",
    )

    assert (
        result.invoice.items[0].line_total
        == Decimal("2500")
    )

    assert not any(
        issue.code == "UNVERIFIED_NUMERIC_VALUE"
        for issue in result.issues
    )

    assert not any(
        correction.field == "items[0].line_total"
        and correction.normalized == "null"
        for correction in result.corrections
    )