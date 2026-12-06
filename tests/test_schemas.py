
from decimal import Decimal

import pytest
from pydantic import ValidationError

from core.schemas import (
    ApprovalDecision,
    Invoice,
    InvoiceItem,
    Issue,
    ValidationResult,
)
from core.state import InvoiceState


def test_valid_invoice():
    invoice = Invoice(
        invoice_id="INV-1001",
        vendor="Widgets Inc.",
        amount="5000.00",
        currency="USD",
        due_date="2026-02-01",
        items=[
            InvoiceItem(
                item_name="WidgetA",
                quantity=10
            )
        ],
    )

    assert invoice.amount == Decimal("5000.00")
    assert invoice.due_date.isoformat() == "2026-02-01"


def test_invalid_business_values_are_preserved():
    invoice = Invoice(
        invoice_id="INV-1009",
        amount="-250.00",
        items=[
            InvoiceItem(
                item_name="WidgetA",
                quantity=-5
            )
        ],
    )

    assert invoice.amount == Decimal("-250.00")
    assert invoice.items[0].quantity == -5
    assert invoice.vendor is None
    assert invoice.due_date is None


def test_fractional_quantity_is_preserved():
    item = InvoiceItem(
        item_name="WidgetA",
        quantity="2.5"
    )

    assert item.quantity == Decimal("2.5")


def test_money_serialization():
    invoice = Invoice(amount="1890.00")

    assert (
        invoice.model_dump(mode="json")["amount"]
        == "1890.00"
    )

    with pytest.raises(ValidationError):
        Invoice(amount="NaN")


def test_validation_severity():
    assert not ValidationResult().passed

    result = ValidationResult(completed=True)
    assert result.passed

    result.issues.append(
        Issue(
            code="OVERDUE",
            message="Overdue",
            severity="WARNING"
        )
    )

    assert result.passed

    result.issues.append(
        Issue(
            code="FX_REVIEW",
            message="Currency review",
            severity="REVIEW"
        )
    )

    assert not result.passed
    assert result.requires_review

    result.issues.append(
        Issue(
            code="INVALID_QUANTITY",
            message="Negative quantity",
            severity="ERROR"
        )
    )

    assert result.has_errors


def test_invalid_approval_decision():
    with pytest.raises(ValidationError):
        ApprovalDecision(
            decision="MAYBE",
            reason="Uncertain"
        )


def test_shared_state():
    state: InvoiceState = {
        "run_id": "test-run",
        "invoice_path": "data/invoices/invoice_1001.txt",
        "status": "PENDING",
        "reflection_attempts": 0,
        "audit_logs": [],
    }

    assert state["status"] == "PENDING"
    assert "approval" not in state