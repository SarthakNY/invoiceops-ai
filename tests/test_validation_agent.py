
from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import pytest

from agents.validation_agent import (
    InventoryAssessment,
    validation_node,
)
from core.llm import LLMError
from core.schemas import (
    ExtractionResult,
    Invoice,
    InvoiceItem,
    Issue,
)
from database.setup_db import initialize_database


AS_OF = date(2026, 1, 25)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "inventory.db"
    initialize_database(path)

    return path


def make_invoice(**overrides):
    values = {
        "invoice_id": "INV-TEST",
        "vendor": "Test Vendor",
        "invoice_date": "2026-01-15",
        "due_date": "2026-02-15",
        "currency": "USD",
        "amount": "2500",
        "items": [
            InvoiceItem(
                item_name="WidgetA",
                quantity=10,
                unit_price=250,
            )
        ],
    }

    values.update(overrides)

    return Invoice(**values)


def run_validation(
    invoice,
    db_path,
    raw_text="",
    llm=None,
    as_of=AS_OF,
):
    state = {
        "extraction": ExtractionResult(
            invoice=invoice,
        ),
        "raw_text": raw_text,
    }

    return validation_node(
        state,
        db_path=db_path,
        llm=llm,
        as_of=as_of,
    )["validation"]


def issue_codes(result):
    return {
        issue.code
        for issue in result.issues
    }


def test_valid_invoice(db_path):
    result = run_validation(
        make_invoice(),
        db_path,
    )

    assert result.completed
    assert result.passed
    assert result.expected_total == 2500

    assert (
        result.inventory_checks[0].status
        == "PASS"
    )


def test_aggregated_inventory(db_path):
    invoice = make_invoice(
        amount="5500",
        items=[
            InvoiceItem(
                item_name="WidgetA",
                quantity=15,
                unit_price=250,
            ),
            InvoiceItem(
                item_name="WidgetA",
                quantity=5,
                unit_price=250,
            ),
            InvoiceItem(
                item_name="WidgetA",
                quantity=2,
                unit_price=250,
            ),
        ],
    )

    result = run_validation(
        invoice,
        db_path,
    )

    assert not result.passed
    assert len(result.inventory_checks) == 1

    check = result.inventory_checks[0]

    assert check.requested_quantity == 22
    assert check.available_stock == 15
    assert check.status == "INSUFFICIENT_STOCK"


def test_unknown_product(db_path):
    invoice = make_invoice(
        amount="500",
        items=[
            InvoiceItem(
                item_name="WidgetC",
                quantity=2,
                unit_price=250,
            )
        ],
    )

    result = run_validation(
        invoice,
        db_path,
    )

    assert "UNKNOWN_ITEM" in issue_codes(result)
    assert not result.passed


def test_out_of_stock(db_path):
    invoice = make_invoice(
        amount="1000",
        items=[
            InvoiceItem(
                item_name="FakeItem",
                quantity=1,
                unit_price=1000,
            )
        ],
    )

    result = run_validation(
        invoice,
        db_path,
    )

    assert "OUT_OF_STOCK" in issue_codes(result)
    assert result.has_errors


def test_invalid_business_values(db_path):
    invoice = make_invoice(
        vendor=None,
        due_date=None,
        amount="-250",
        items=[
            InvoiceItem(
                item_name="WidgetA",
                quantity=-5,
                unit_price=250,
            )
        ],
    )

    result = run_validation(
        invoice,
        db_path,
    )

    codes = issue_codes(result)

    assert "MISSING_REQUIRED_FIELD" in codes
    assert "INVALID_QUANTITY" in codes
    assert "INVALID_INVOICE_AMOUNT" in codes
    assert not result.passed


def test_total_mismatch(db_path):
    result = run_validation(
        make_invoice(amount="2550"),
        db_path,
    )

    assert "TOTAL_MISMATCH" in issue_codes(result)
    assert result.expected_total == 2500
    assert result.total_difference == 50


def test_tax_and_shipping(db_path):
    invoice = make_invoice(
        subtotal="2500",
        tax_rate="0.05",
        tax_amount="125",
        shipping="150",
        amount="2775",
    )

    result = run_validation(
        invoice,
        db_path,
    )

    assert result.expected_total == Decimal("2775")
    assert result.total_difference == 0
    assert result.passed


def test_tax_mismatch(db_path):
    invoice = make_invoice(
        tax_rate="0.05",
        tax_amount="100",
        amount="2600",
    )

    result = run_validation(
        invoice,
        db_path,
    )

    assert (
        "TAX_AMOUNT_MISMATCH"
        in issue_codes(result)
    )

    assert not result.passed


def test_foreign_currency_and_overdue(db_path):
    invoice = make_invoice(
        currency="EUR",
        due_date="2026-01-20",
    )

    result = run_validation(
        invoice,
        db_path,
    )

    codes = issue_codes(result)

    assert "UNSUPPORTED_CURRENCY" in codes
    assert "OVERDUE_INVOICE" in codes
    assert result.requires_review
    assert not result.passed


def test_suspicious_instructions(db_path):
    result = run_validation(
        make_invoice(),
        db_path,
        raw_text="Urgent: wire payment immediately.",
    )

    assert (
        "SUSPICIOUS_PAYMENT_INSTRUCTIONS"
        in issue_codes(result)
    )

    assert result.requires_review


def test_missing_extraction(db_path):
    state = validation_node(
        {},
        db_path=db_path,
    )

    assert state["status"] == "FAILED"
    assert not state["validation"].completed
    assert not state["validation"].passed


def test_inventory_database_failure(tmp_path):
    result = run_validation(
        make_invoice(),
        tmp_path / "missing.db",
    )

    assert (
        "INVENTORY_LOOKUP_FAILED"
        in issue_codes(result)
    )

    assert not result.completed
    assert not result.passed


def test_model_inventory_investigation(db_path):
    llm = Mock()

    def investigate(**kwargs):
        tool = kwargs["tools"][0]

        response = tool.execute(
            '{"item":"WidgetA"}'
        )

        assert response["stock"] == 15

        return InventoryAssessment(
            summary="Stock is sufficient."
        )

    llm.complete_structured.side_effect = investigate

    result = run_validation(
        make_invoice(),
        db_path,
        llm=llm,
    )

    assert result.passed
    llm.complete_structured.assert_called_once()


def test_model_failure_fallback(db_path):
    llm = Mock()

    llm.complete_structured.side_effect = LLMError(
        "Model unavailable"
    )

    result = run_validation(
        make_invoice(),
        db_path,
        llm=llm,
    )

    assert result.completed
    assert result.passed

    assert (
        "MODEL_INVENTORY_CHECK_FAILED"
        in issue_codes(result)
    )


def test_ingestion_issues_are_preserved(db_path):
    extraction = ExtractionResult(
        invoice=make_invoice(),
        issues=[
            Issue(
                code="UNVERIFIED_NUMERIC_VALUE",
                message="Source value could not be verified.",
                severity="REVIEW",
                field="amount",
            )
        ],
    )

    state = validation_node(
        {"extraction": extraction},
        db_path=db_path,
        as_of=AS_OF,
    )

    result = state["validation"]

    assert result.requires_review
    assert not result.passed