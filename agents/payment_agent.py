import logging
from decimal import Decimal
from pathlib import Path

from agents.approval_agent import policy_decision
from agents.validation_agent import validation_node
from core.config import DATABASE_PATH
from core.schemas import PaymentResult
from core.state import InvoiceState
from tools.payment_tools import execute_mock_payment, record_payment_event

logger = logging.getLogger(__name__)


def payment_node(state: InvoiceState, db_path: str | Path = DATABASE_PATH) -> InvoiceState:
    extraction = state.get('extraction')
    invoice = extraction.invoice if extraction is not None else None
    approval = state.get('approval')
    validation = state.get('validation')
    reflection = state.get('reflection')
    digest = state.get('document_sha256')
    run_id = state.get('run_id')

    def finish(result: PaymentResult, status: str, persist: bool = True) -> InvoiceState:
        if persist:
            if not record_payment_event(result, invoice, digest, run_id, db_path):
                logger.error('Payment audit persistence unavailable: %s', result.reason)
        logger.info('Payment outcome: invoice=%s status=%s reason=%s',
                    invoice.invoice_id if invoice else None, result.status, result.reason)
        return {'payment': result, 'status': status}

    if approval is not None and approval.decision == 'REJECTED':
        return finish(PaymentResult(status='SKIPPED', reason=f'REJECTED: {approval.reason}'), 'REJECTED')
    if (invoice is None or validation is None or approval is None or reflection is None
            or state.get('status') == 'FAILED'):
        return finish(PaymentResult(status='SKIPPED', reason='Incomplete payment authorization evidence.'), 'REVIEW_REQUIRED')
    if (approval.decision != 'APPROVED' or approval.requires_vp_review
            or not validation.passed or not reflection.consistent
            or policy_decision(state).decision != 'APPROVED'):
        return finish(PaymentResult(status='SKIPPED', reason='Payment not authorized: ' + approval.reason), 'REVIEW_REQUIRED')
    if any(issue.severity in {'ERROR', 'REVIEW'} for issue in extraction.issues):
        return finish(PaymentResult(status='SKIPPED', reason='Unresolved extraction issues.'), 'REVIEW_REQUIRED')
    if validation.expected_total != invoice.amount or validation.total_difference != Decimal('0'):
        return finish(PaymentResult(status='SKIPPED', reason='Missing or inconsistent financial reconciliation evidence.'), 'REVIEW_REQUIRED')
    if invoice.revision and invoice.revision.strip():
        return finish(PaymentResult(status='SKIPPED', reason='REVISED_INVOICE: manual reconciliation required.'), 'REVIEW_REQUIRED')
    if not digest:
        return finish(PaymentResult(status='SKIPPED', reason='Document fingerprint is missing.'), 'REVIEW_REQUIRED')

    # Re-run deterministic rules against the current inventory snapshot. No model invocation.
    try:
        fresh = validation_node(state, db_path=db_path)['validation']
    except Exception:
        logger.exception('Payment preflight validation failed.')
        return finish(PaymentResult(status='FAILED', reason='Payment preflight validation failed.'), 'FAILED')
    if not fresh.completed:
        return finish(PaymentResult(status='FAILED', reason='Unable to complete payment preflight.'), 'FAILED')
    if not fresh.passed or fresh.expected_total != invoice.amount or fresh.total_difference != Decimal('0'):
        return finish(PaymentResult(status='SKIPPED', reason='Payment preflight found unresolved validation issues.'), 'REVIEW_REQUIRED')

    result = execute_mock_payment(invoice, digest, db_path=db_path, run_id=run_id)
    status = {'PAID': 'PAID', 'DUPLICATE': 'DUPLICATE', 'FAILED': 'FAILED', 'SKIPPED': 'REVIEW_REQUIRED'}[result.status]
    # The transaction primitive already records the event atomically with its outcome.
    return finish(result, status, persist=False)