
from typing import Any, Literal, TypedDict

from core.schemas import (
    ApprovalDecision,
    ExtractionResult,
    PaymentResult,
    ReflectionResult,
    ValidationResult,
)


class InvoiceState(TypedDict, total=False):
    run_id: str
    invoice_path: str
    raw_text: str
    document_sha256: str

    extraction: ExtractionResult
    validation: ValidationResult
    approval: ApprovalDecision
    reflection: ReflectionResult
    reflection_attempts: int
    payment: PaymentResult

    status: Literal[
        "PENDING",
        "PROCESSING",
        "PAID",
        "REJECTED",
        "REVIEW_REQUIRED",
        "DUPLICATE",
        "FAILED",
    ]

    audit_logs: list[dict[str, Any]]