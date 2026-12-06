import json

import pytest

from core.reporting import batch_report, exit_code, invoice_report, render_text
from core.schemas import ExtractionResult, Invoice, PaymentResult, ValidationResult


def test_report_preserves_decimal_and_excludes_raw_text():
    state = {'run_id': 'run-1', 'status': 'PAID', 'raw_text': 'PRIVATE RAW TEXT',
             'extraction': ExtractionResult(invoice=Invoice(invoice_id='INV-1', vendor='Vendor',
                                                           amount='12.30', currency='USD')),
             'validation': ValidationResult(completed=True),
             'payment': PaymentResult(status='PAID', reason='Mock payment', transaction_id='PAY-1',
                                      amount='12.30', currency='USD'),
             'audit_logs': [{'duration_ms': 3.5}, {'duration_ms': 1.25}]}
    report = invoice_report(state)
    assert report['amount'] == '12.30'
    assert report['payment']['amount'] == '12.30'
    assert report['validation_passed'] is True
    assert report['duration_ms'] == 4.75
    assert 'PRIVATE RAW TEXT' not in json.dumps(report)


def test_failed_report_without_invoice():
    report = invoice_report({'status': 'FAILED'})
    assert report['invoice_id'] is None
    assert report['payment'] is None
    assert report['validation_passed'] is None


def test_batch_counts_only_new_payments():
    def payment(status, transaction, amount, currency):
        return {'status': status, 'payment': {'status': status, 'transaction_id': transaction,
                                             'amount': amount, 'currency': currency}}
    reports = [payment('PAID', 'PAY-1', '0.10', 'USD'),
               payment('PAID', 'PAY-2', '0.20', 'USD'),
               payment('DUPLICATE', 'PAY-1', '0.10', 'USD'),
               payment('PAID', 'PAY-1', '0.10', 'USD'),
               payment('PAID', 'PAY-3', '5.00', 'EUR'),
               {'status': 'REJECTED'}]
    summary = batch_report(reports, len(reports))
    assert summary['mock_payments_by_currency'] == {'EUR': '5.00', 'USD': '0.30'}
    assert summary['status_counts']['DUPLICATE'] == 1
    assert summary['processed'] == 6


@pytest.mark.parametrize('status,expected', [('PAID', 0), ('DUPLICATE', 0), ('REJECTED', 2),
                                            ('REVIEW_REQUIRED', 2), ('FAILED', 1)])
def test_exit_codes(status, expected):
    assert exit_code(batch_report([{'status': status}], 1)) == expected


def test_audit_error_preserves_paid_status_but_fails_command():
    summary = batch_report([{'status': 'PAID'}], 2, errors=['Audit write failed'])
    assert summary['status_counts']['PAID'] == 1
    assert summary['not_processed'] == 1
    assert exit_code(summary) == 1
    assert 'Audit write failed' in render_text(summary)
