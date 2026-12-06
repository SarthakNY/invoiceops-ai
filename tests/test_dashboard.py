import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from core import dashboard
from core.dashboard import UploadedInvoice, ledger_paths, ledger_snapshot, process_invoices, validate_inputs
from core.schemas import ExtractionResult, Invoice, PaymentResult


@pytest.fixture
def destinations(tmp_path):
    return {'db_path': tmp_path / 'ledger.db', 'log_file': tmp_path / 'audit.jsonl'}


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / 'invoice.txt'
    path.write_text('Invoice INV-1', encoding='utf-8')
    return path


def state(path, status='PAID'):
    return {'run_id': 'run-1', 'invoice_path': str(path), 'status': status,
            'extraction': ExtractionResult(invoice=Invoice(invoice_id='INV-1', vendor='Vendor', amount='5', currency='USD')),
            'payment': PaymentResult(status=status if status in {'PAID', 'DUPLICATE'} else 'SKIPPED',
                                     reason='Example', transaction_id='PAY-1' if status in {'PAID','DUPLICATE'} else None,
                                     amount='5', currency='USD'), 'audit_logs': []}


def test_ledger_isolation():
    demo_db, demo_log = ledger_paths()
    cli_db, cli_log = ledger_paths(True)
    assert demo_db != cli_db
    assert demo_log != cli_log
    assert demo_db.parent == demo_log.parent


def test_empty_selection():
    with pytest.raises(ValueError):
        validate_inputs([], [])


@pytest.mark.parametrize('name,content', [('bad.exe', b'x'), ('empty.txt', b'')])
def test_invalid_upload(name, content):
    with pytest.raises(ValueError):
        validate_inputs([], [UploadedInvoice(name, content)])


def test_upload_limits(monkeypatch):
    monkeypatch.setattr(dashboard, 'MAX_UPLOAD_BYTES', 5)
    monkeypatch.setattr(dashboard, 'MAX_BATCH_BYTES', 6)
    with pytest.raises(ValueError):
        validate_inputs([], [UploadedInvoice('big.txt', b'123456')])
    with pytest.raises(ValueError):
        validate_inputs([], [UploadedInvoice('a.txt', b'1234'), UploadedInvoice('b.txt', b'1234')])


def test_sample_processing_and_audit(monkeypatch, sample, destinations):
    monkeypatch.setattr(dashboard, 'initialize_database', Mock())
    monkeypatch.setattr(dashboard, 'run_invoice', Mock(return_value=state(sample)))
    progress = Mock()
    result = process_invoices([sample], [], **destinations, on_progress=progress)
    assert result['status_counts']['PAID'] == 1
    assert result['mock_payments_by_currency'] == {'USD': '5'}
    assert progress.call_count == 2
    audit = [json.loads(line) for line in destinations['log_file'].read_text().splitlines()]
    assert audit[-1]['event'] == 'run_completed'
    assert audit[-1]['transaction_id'] == 'PAY-1'


def test_uploaded_files_are_isolated_and_cleaned(monkeypatch, destinations):
    monkeypatch.setattr(dashboard, 'initialize_database', Mock())
    observed = []
    def run(path, *, db_path):
        observed.append(path)
        assert path.read_bytes() == b'example'
        return state(path)
    monkeypatch.setattr(dashboard, 'run_invoice', run)
    result = process_invoices([], [UploadedInvoice('../invoice.txt', b'example'), UploadedInvoice('invoice.txt', b'example')], **destinations)
    assert result['processed'] == 2
    assert observed[0] != observed[1]
    assert all(not p.exists() for p in observed)
    assert all(r['invoice_path'] == 'invoice.txt' for r in result['results'])


def test_duplicate_excluded_from_totals(monkeypatch, sample, destinations):
    monkeypatch.setattr(dashboard, 'initialize_database', Mock())
    monkeypatch.setattr(dashboard, 'run_invoice', Mock(side_effect=[state(sample), state(sample, 'DUPLICATE')]))
    result = process_invoices([sample, sample], [], **destinations)
    assert result['status_counts']['DUPLICATE'] == 1
    assert result['mock_payments_by_currency'] == {'USD': '5'}


def test_audit_failure_preserves_payment_and_stops(monkeypatch, sample, destinations):
    monkeypatch.setattr(dashboard, 'initialize_database', Mock())
    run = Mock(return_value=state(sample))
    monkeypatch.setattr(dashboard, 'run_invoice', run)
    monkeypatch.setattr(dashboard, 'persist_run_audit', Mock(side_effect=OSError('disk full')))
    result = process_invoices([sample, sample], [], **destinations)
    assert result['status_counts']['PAID'] == 1
    assert result['not_processed'] == 1
    assert result['errors']
    run.assert_called_once()


def test_workflow_exception_not_retried(monkeypatch, sample, destinations):
    monkeypatch.setattr(dashboard, 'initialize_database', Mock())
    run = Mock(side_effect=RuntimeError('unknown outcome'))
    monkeypatch.setattr(dashboard, 'run_invoice', run)
    result = process_invoices([sample, sample], [], **destinations)
    assert result['processed'] == 0
    assert result['errors']
    run.assert_called_once()


def test_destination_collision(sample, destinations):
    original = sample.read_bytes()
    result = process_invoices([sample], [], db_path=sample, log_file=destinations['log_file'])
    assert result['errors']
    assert sample.read_bytes() == original


def test_missing_ledger_is_not_created(tmp_path):
    path = tmp_path / 'missing.db'
    assert ledger_snapshot(path)['transaction_count'] == 0
    assert not path.exists()


def test_read_only_history_and_total(tmp_path):
    path = tmp_path / 'ledger.db'
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript('''
            CREATE TABLE inventory(item TEXT, stock INTEGER);
            INSERT INTO inventory VALUES ('WidgetA', 15);
            CREATE TABLE payment_transactions(transaction_id TEXT, invoice_id TEXT, vendor TEXT, amount_cents INTEGER, currency TEXT, paid_at TEXT);
            INSERT INTO payment_transactions VALUES ('PAY-1','INV-1','Vendor',125,'USD','2026-01-01');
            INSERT INTO payment_transactions VALUES ('PAY-2','INV-2','Vendor',250,'USD','2026-01-02');
            CREATE TABLE payment_events(event_id TEXT, run_id TEXT, invoice_id TEXT, vendor TEXT, status TEXT, reason TEXT, transaction_id TEXT, created_at TEXT);
            INSERT INTO payment_events VALUES ('E1','R1','INV-1','Vendor','PAID','Mock','PAY-1','2026-01-01');
        ''')
    snapshot = ledger_snapshot(path, limit=1)
    assert snapshot['transaction_count'] == 2
    assert snapshot['event_count'] == 1
    assert snapshot['transactions'][0]['transaction_id'] == 'PAY-2'
    assert snapshot['transactions'][0]['amount'] == '2.50'
    assert snapshot['totals'] == [{'currency': 'USD', 'amount': '3.75'}]
    assert snapshot['inventory'] == [{'item': 'WidgetA', 'stock': 15}]
    path.unlink()
