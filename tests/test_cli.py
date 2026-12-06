import json
from unittest.mock import Mock

import pytest

import main as cli
from core.schemas import PaymentResult


@pytest.fixture
def setup(tmp_path, monkeypatch):
    initialize = Mock()
    monkeypatch.setattr(cli, 'initialize_database', initialize)
    calls = []

    def run(path, *, db_path):
        calls.append(path.name)
        status = 'REJECTED' if 'bad' in path.name else 'PAID'
        return {'run_id': f'run-{len(calls)}', 'invoice_path': str(path), 'status': status,
                'payment': PaymentResult(status='PAID' if status == 'PAID' else 'SKIPPED',
                                         reason='Fixture', transaction_id=f'PAY-{len(calls)}' if status == 'PAID' else None,
                                         amount='12.30' if status == 'PAID' else None, currency='USD'),
                'audit_logs': [{'stage': 'payment', 'duration_ms': 1.5}]}

    monkeypatch.setattr(cli, 'run_invoice', run)
    log = tmp_path / 'logs' / 'audit.jsonl'
    args = ['--db-path', str(tmp_path / 'inventory.db'), '--log-file', str(log), '--json']
    return args, calls, log, initialize


def test_single_invoice_json(setup, tmp_path, capsys):
    args, calls, log, initialize = setup
    assert cli.main(['--invoice_path', str(tmp_path / 'valid.txt'), *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status_counts']['PAID'] == 1
    assert result['mock_payments_by_currency'] == {'USD': '12.30'}
    assert calls == ['valid.txt']
    assert len(log.read_text().splitlines()) == 2
    initialize.assert_called_once()


def test_batch_sorted_and_filters_unsupported(setup, tmp_path, capsys):
    args, calls, log, _ = setup
    invoices = tmp_path / 'invoices'
    invoices.mkdir()
    for filename in ['b_bad.txt', 'A.PDF', 'README.md', 'c.json']:
        (invoices / filename).touch()
    (invoices / 'directory.txt').mkdir()
    assert cli.main(['--batch', '--batch-dir', str(invoices), *args]) == 2
    summary = json.loads(capsys.readouterr().out)
    assert calls == ['A.PDF', 'b_bad.txt', 'c.json']
    assert summary['status_counts']['REJECTED'] == 1
    assert summary['mock_payments_by_currency'] == {'USD': '24.60'}
    assert len(log.read_text().splitlines()) == 6


def test_text_output(setup, tmp_path, capsys):
    args, _, _, _ = setup
    assert cli.main(['--invoice_path', str(tmp_path / 'valid.txt'), *args[:-1]]) == 0
    assert 'Final status: PAID' in capsys.readouterr().out


def test_empty_batch(setup, tmp_path, capsys):
    args, calls, _, initialize = setup
    folder = tmp_path / 'empty'
    folder.mkdir()
    assert cli.main(['--batch', '--batch-dir', str(folder), *args]) == 1
    assert json.loads(capsys.readouterr().out)['errors']
    assert calls == []
    initialize.assert_not_called()


def test_conflicting_modes():
    with pytest.raises(SystemExit) as error:
        cli.parse_args(['--batch', '--invoice_path', 'a.txt'])
    assert error.value.code == 2


def test_audit_path_cannot_overwrite_input(setup, tmp_path, capsys):
    args, calls, _, initialize = setup
    source = tmp_path / 'invoice.txt'
    source.write_text('original invoice')
    assert cli.main(['--invoice_path', str(source), *args, '--log-file', str(source)]) == 1
    assert source.read_text() == 'original invoice'
    assert calls == []
    initialize.assert_not_called()
    assert json.loads(capsys.readouterr().out)['errors']


def test_setup_failure_stops_before_payment(setup, tmp_path, capsys):
    args, calls, _, initialize = setup
    initialize.side_effect = OSError('Database unavailable')
    assert cli.main(['--invoice_path', str(tmp_path / 'valid.txt'), *args]) == 1
    assert calls == []
    assert json.loads(capsys.readouterr().out)['not_processed'] == 1


def test_audit_failure_retains_payment_and_stops_batch(setup, tmp_path, monkeypatch, capsys):
    args, calls, _, _ = setup
    for name in ('a.txt', 'b.txt'):
        (tmp_path / name).touch()
    monkeypatch.setattr(cli, 'persist_run_audit', Mock(side_effect=OSError('Disk full')))
    assert cli.main(['--batch', '--batch-dir', str(tmp_path), *args]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert calls == ['a.txt']
    assert summary['status_counts']['PAID'] == 1
    assert summary['not_processed'] == 1
    assert summary['errors']


def test_unexpected_workflow_error_does_not_retry(setup, tmp_path, monkeypatch, capsys):
    args, _, _, _ = setup
    runner = Mock(side_effect=RuntimeError('Unexpected'))
    monkeypatch.setattr(cli, 'run_invoice', runner)
    assert cli.main(['--invoice_path', str(tmp_path / 'valid.txt'), *args]) == 1
    runner.assert_called_once()
    assert 'Payment outcome may be unknown' in json.loads(capsys.readouterr().out)['errors'][0]
