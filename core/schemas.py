
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Schema(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        allow_inf_nan=False
    )


class InvoiceItem(Schema):
    item_name: str | None = None
    raw_item_name: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    line_total: Decimal | None = None
    note: str | None = None


class Invoice(Schema):
    invoice_id: str | None = None
    revision: str | None = None
    vendor: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    raw_due_date: str | None = None
    currency: str | None = None
    items: list[InvoiceItem] = Field(default_factory=list)
    subtotal: Decimal | None = None
    tax_rate: Decimal | None = None
    tax_amount: Decimal | None = None
    shipping: Decimal | None = None
    discount: Decimal | None = None
    amount: Decimal | None = None
    payment_terms: str | None = None
    notes: str | None = None


class Issue(Schema):
    code: str
    message: str
    severity: Literal["ERROR", "REVIEW", "WARNING"]
    field: str | None = None


class Correction(Schema):
    field: str
    original: str
    normalized: str
    reason: str


class ExtractionResult(Schema):
    invoice: Invoice | None = None
    issues: list[Issue] = Field(default_factory=list)
    corrections: list[Correction] = Field(default_factory=list)


class InventoryCheck(Schema):
    item_name: str
    requested_quantity: Decimal
    available_stock: int | None = None
    status: Literal[
        "PASS",
        "UNKNOWN_ITEM",
        "OUT_OF_STOCK",
        "INSUFFICIENT_STOCK"
    ]


class ValidationResult(Schema):
    completed: bool = False
    issues: list[Issue] = Field(default_factory=list)
    inventory_checks: list[InventoryCheck] = Field(
        default_factory=list
    )
    expected_total: Decimal | None = None
    total_difference: Decimal | None = None

    @property
    def has_errors(self) -> bool:
        return any(
            issue.severity == "ERROR"
            for issue in self.issues
        )

    @property
    def requires_review(self) -> bool:
        return any(
            issue.severity == "REVIEW"
            for issue in self.issues
        )

    @property
    def passed(self) -> bool:
        return (
            self.completed
            and not self.has_errors
            and not self.requires_review
        )


class ApprovalDecision(Schema):
    decision: Literal[
        "APPROVED",
        "REJECTED",
        "REVIEW_REQUIRED"
    ]
    reason: str
    reason_codes: list[str] = Field(default_factory=list)
    requires_vp_review: bool = False


class ReflectionResult(Schema):
    consistent: bool
    feedback: str


class PaymentResult(Schema):
    status: Literal[
        "PAID",
        "FAILED",
        "SKIPPED",
        "DUPLICATE"
    ]
    reason: str
    transaction_id: str | None = None
    amount: Decimal | None = None
    currency: str | None = None