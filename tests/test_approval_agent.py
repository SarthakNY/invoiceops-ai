import json
from unittest.mock import Mock

import pytest

from agents.approval_agent import ApprovalProposal, approval_node, policy_decision
from core.llm import LLMError
from core.schemas import (
    ExtractionResult,
    Invoice,
    InvoiceItem,
    Issue,
    ReflectionResult,
    ValidationResult,
)


def make_state(amount="5000", currency="USD", issues=None, completed=True):
    invoice = Invoice(
        invoice_id="INV-TEST",
        vendor="Test Vendor",
        invoice_date="2026-01-15",
        due_date="2026-02-15",
        currency=currency,
        amount=amount,
        items=[
            InvoiceItem(item_name="WidgetA", quantity=10, unit_price=250),
            InvoiceItem(item_name="WidgetB", quantity=5, unit_price=500),
        ],
    )
    return {
        "extraction": ExtractionResult(invoice=invoice),
        "validation": ValidationResult(completed=completed, issues=issues or []),
        "status": "PROCESSING",
    }


def make_proposal(decision="APPROVED", requires_vp_review=False):
    return ApprovalProposal(
        decision=decision,
        reason="Based on supplied validation evidence.",
        requires_vp_review=requires_vp_review,
    )


def make_reflection(consistent=True):
    return ReflectionResult(
        consistent=consistent,
        feedback="Decision matches policy." if consistent else "Decision requires correction.",
    )


def test_valid_invoice_policy():
    result = policy_decision(make_state())
    assert result.decision == "APPROVED"
    assert not result.requires_vp_review


@pytest.mark.parametrize("amount, expected, vp_review", [
    ("10000", "APPROVED", False),
    ("10000.01", "REVIEW_REQUIRED", True),
])
def test_approval_threshold(amount, expected, vp_review):
    result = policy_decision(make_state(amount=amount))
    assert result.decision == expected
    assert result.requires_vp_review == vp_review


def test_validation_errors():
    state = make_state(amount="15000", issues=[
        Issue(code="INSUFFICIENT_STOCK", message="Insufficient inventory.", severity="ERROR"),
    ])
    result = policy_decision(state)
    assert result.decision == "REJECTED"
    assert result.requires_vp_review
    assert "INSUFFICIENT_STOCK" in result.reason_codes


def test_review_issues():
    state = make_state(currency="EUR", issues=[
        Issue(code="UNSUPPORTED_CURRENCY", message="Currency review required.", severity="REVIEW"),
    ])
    result = policy_decision(state)
    assert result.decision == "REVIEW_REQUIRED"


def test_incomplete_validation():
    llm = Mock()
    result = approval_node(make_state(completed=False), llm=llm)
    assert result["approval"].decision == "REVIEW_REQUIRED"
    assert result["reflection_attempts"] == 0
    llm.complete_structured.assert_not_called()


def test_consistent_approval():
    llm = Mock()
    llm.complete_structured.side_effect = [make_proposal("APPROVED"), make_reflection(True)]
    result = approval_node(make_state(), llm=llm)
    assert result["approval"].decision == "APPROVED"
    assert result["reflection"].consistent
    assert result["reflection_attempts"] == 1
    assert llm.complete_structured.call_count == 2


def test_reflection_revision():
    llm = Mock()
    llm.complete_structured.side_effect = [
        make_proposal("REJECTED"), make_reflection(False),
        make_proposal("APPROVED"), make_reflection(True),
    ]
    result = approval_node(make_state(), llm=llm)
    assert result["approval"].decision == "APPROVED"
    assert result["reflection"].consistent
    assert result["reflection_attempts"] == 2


def test_reflection_limit():
    llm = Mock()
    llm.complete_structured.side_effect = [
        make_proposal("APPROVED"), make_reflection(False),
        make_proposal("APPROVED"), make_reflection(False),
    ]
    result = approval_node(make_state(), llm=llm)
    assert result["approval"].decision == "REVIEW_REQUIRED"
    assert not result["reflection"].consistent
    assert result["reflection_attempts"] == 2


def test_model_failure_blocks_approval():
    llm = Mock()
    llm.complete_structured.side_effect = LLMError("Model unavailable")
    result = approval_node(make_state(), llm=llm)
    assert result["approval"].decision == "REVIEW_REQUIRED"
    assert not result["reflection"].consistent


def test_llm_cannot_override_rejection():
    state = make_state(issues=[
        Issue(code="INSUFFICIENT_STOCK", message="Insufficient inventory.", severity="ERROR"),
    ])
    llm = Mock()
    llm.complete_structured.side_effect = [
        make_proposal("APPROVED"), make_reflection(True),
        make_proposal("APPROVED"), make_reflection(True),
    ]
    result = approval_node(state, llm=llm)
    assert result["approval"].decision == "REJECTED"
    assert not result["reflection"].consistent


def test_missing_extraction():
    llm = Mock()
    result = approval_node({}, llm=llm)
    assert result["approval"].decision == "REVIEW_REQUIRED"
    assert result["reflection_attempts"] == 0
    llm.complete_structured.assert_not_called()


def test_warning_only_invoice_approves():
    state = make_state(issues=[
        Issue(code="OVERDUE_INVOICE", message="Invoice is overdue.", severity="WARNING"),
        Issue(code="DEFAULT_CURRENCY_APPLIED", message="Default USD applied.", severity="WARNING"),
    ])
    llm = Mock()

    def respond(**kwargs):
        payload = json.loads(kwargs["user_prompt"])
        evidence = payload["evidence"]["validation"]
        assert evidence["passed"] is True
        assert evidence["blocking_issues"] == []
        assert len(evidence["non_blocking_warnings"]) == 2
        if kwargs["output_schema"] is ApprovalProposal:
            assert "reason_codes" not in ApprovalProposal.model_fields
            return ApprovalProposal(
                decision="APPROVED",
                reason="Stock and totals pass; the overdue warning is non-blocking.",
                requires_vp_review=False,
            )
        assert "reason_codes" not in payload["proposed_decision"]
        assert "reason_codes" not in payload["authoritative_policy"]
        return make_reflection(True)

    llm.complete_structured.side_effect = respond
    result = approval_node(state, llm=llm)
    assert result["approval"].decision == "APPROVED"
    assert result["approval"].reason_codes == ["VALIDATION_PASSED"]
    assert result["reflection"].consistent
    assert len(state["validation"].issues) == 2


def test_duplicate_issue_codes_are_deduplicated():
    state = make_state(issues=[
        Issue(code="UNVERIFIED_NUMERIC_VALUE", message="First unverified value.", severity="REVIEW", field="items[0].line_total"),
        Issue(code="UNVERIFIED_NUMERIC_VALUE", message="Second unverified value.", severity="REVIEW", field="items[1].line_total"),
    ])
    result = policy_decision(state)
    assert result.decision == "REVIEW_REQUIRED"
    assert result.reason_codes == ["UNVERIFIED_NUMERIC_VALUE"]
    assert "First unverified value." in result.reason
    assert "Second unverified value." in result.reason


def test_wrong_vp_flag_cannot_authorize_payment():
    llm = Mock()
    llm.complete_structured.side_effect = [
        make_proposal("APPROVED", True), make_reflection(True),
        make_proposal("APPROVED", True), make_reflection(True),
    ]
    result = approval_node(make_state(), llm=llm)
    assert result["approval"].decision == "REVIEW_REQUIRED"
    assert not result["reflection"].consistent
    assert result["reflection_attempts"] == 2