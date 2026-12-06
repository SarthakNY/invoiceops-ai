from collections import Counter, defaultdict
from decimal import Decimal
from typing import Any

from core.state import InvoiceState

TERMINAL_STATUSES = ('PAID', 'REJECTED', 'REVIEW_REQUIRED', 'DUPLICATE', 'FAILED')


def _dump(model):
    return model.model_dump(mode='json') if model is not None else None


def invoice_report(state: InvoiceState) -> dict[str, Any]:
    """Return an explicit JSON-safe projection; omit raw document text."""
    extraction = state.get('extraction')
    validation = state.get('validation')
    payment = state.get('payment')
    invoice = extraction.invoice if extraction is not None else None
    audit = state.get('audit_logs', [])
    return {
        'run_id': state.get('run_id'),
        'invoice_path': state.get('invoice_path'),
        'document_sha256': state.get('document_sha256'),
        'status': state.get('status', 'FAILED'),
        'invoice_id': invoice.invoice_id if invoice is not None else None,
        'vendor': invoice.vendor if invoice is not None else None,
        'amount': str(invoice.amount) if invoice is not None and invoice.amount is not None else None,
        'currency': invoice.currency if invoice is not None else None,
        'extraction': _dump(extraction),
        'validation': _dump(validation),
        'validation_passed': validation.passed if validation is not None else None,
        'approval': _dump(state.get('approval')),
        'reflection': _dump(state.get('reflection')),
        'reflection_attempts': state.get('reflection_attempts', 0),
        'payment': _dump(payment),
        'duration_ms': round(sum(e.get('duration_ms', 0) for e in audit), 3),
        'audit_logs': audit,
    }


def batch_report(reports: list[dict], requested_count: int, *, errors: list[str] | None = None) -> dict:
    counts = Counter(report['status'] for report in reports)
    totals = defaultdict(Decimal)
    seen_transactions = set()
    for report in reports:
        payment = report.get('payment') or {}
        transaction = payment.get('transaction_id')
        if (report['status'] == 'PAID' and payment.get('status') == 'PAID'
                and transaction and transaction not in seen_transactions
                and payment.get('amount') is not None and payment.get('currency')):
            totals[payment['currency']] += Decimal(payment['amount'])
            seen_transactions.add(transaction)
    return {
        'requested': requested_count,
        'processed': len(reports),
        'not_processed': requested_count - len(reports),
        'status_counts': {status: counts[status] for status in TERMINAL_STATUSES},
        'mock_payments_by_currency': {currency: format(value, 'f') for currency, value in sorted(totals.items())},
        'duration_ms': round(sum(report.get('duration_ms', 0) for report in reports), 3),
        'errors': list(errors or []),
        'results': reports,
    }


def render_text(summary: dict) -> str:
    lines = []
    for report in summary['results']:
        payment = report.get('payment') or {}
        approval = report.get('approval') or {}
        lines.extend([
            '', '=' * 64,
            f"Invoice: {report.get('invoice_id') or 'Unavailable'}",
            f"File: {report.get('invoice_path')}",
            f"Vendor: {report.get('vendor') or 'Unavailable'}",
            f"Amount: {report.get('amount') or 'Unavailable'} {report.get('currency') or ''}",
            f"Run ID: {report.get('run_id') or 'Unavailable'}",
            f"Validation passed: {report.get('validation_passed')}",
            f"Approval: {approval.get('decision', 'Unavailable')}",
            f"Payment: {payment.get('status', 'Unavailable')}",
            f"Reason: {payment.get('reason') or approval.get('reason') or report.get('error', 'Unavailable')}",
            f"Transaction: {payment.get('transaction_id') or '-'}",
            f"Final status: {report['status']}",
            f"Stage duration: {report.get('duration_ms', 0) / 1000:.2f}s",
        ])
        issues = (report.get('validation') or report.get('extraction') or {}).get('issues', [])
        for issue in issues:
            lines.append(f"  {issue['severity']} [{issue['code']}]: {issue['message']}")
    lines.extend(['', '=' * 64, 'PROCESSING SUMMARY',
                  f"Processed: {summary['processed']}/{summary['requested']}"])
    for status, count in summary['status_counts'].items():
        lines.append(f'{status}: {count}')
    for currency, amount in summary['mock_payments_by_currency'].items():
        lines.append(f'Mock payments in this run: {amount} {currency}')
    if not summary['mock_payments_by_currency']:
        lines.append('Mock payments in this run: none')
    for error in summary['errors']:
        lines.append(f'ERROR: {error}')
    return '\n'.join(lines)


def exit_code(summary: dict) -> int:
    counts = summary['status_counts']
    if summary['errors'] or summary['not_processed'] or counts['FAILED']:
        return 1
    if counts['REJECTED'] or counts['REVIEW_REQUIRED']:
        return 2
    return 0
