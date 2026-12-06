import json

import pytest

from core.audit import append_stage_event, persist_run_audit, prepare_audit_file
from core.schemas import PaymentResult


def test_stage_event_preserves_original_state():
    state = {'run_id': 'run-1', 'audit_logs': [], 'status': 'PENDING'}
    updates = append_stage_event(state, {'status': 'PROCESSING'}, 'ingestion', 1.23456)
    assert state['audit_logs'] == []
    event = updates['audit_logs'][0]
    assert event['run_id'] == 'run-1'
    assert event['duration_ms'] == 1.235
    assert event['stage'] == 'ingestion'
    assert event['status'] == 'PROCESSING'


def test_prepare_creates_parent(tmp_path):
    path = tmp_path / 'logs' / 'processing.jsonl'
    prepare_audit_file(path)
    assert path.read_text() == ''


def test_persist_stage_and_terminal_event(tmp_path):
    path = tmp_path / 'audit.jsonl'
    state = {'run_id': 'run-1', 'status': 'PAID', 'raw_text': 'PRIVATE RAW TEXT',
             'payment': PaymentResult(status='PAID', reason='Mock payment',
                                      transaction_id='PAY-1', amount=5000, currency='USD'),
             'audit_logs': [{'run_id': 'run-1', 'stage': 'payment', 'duration_ms': 2.5}]}
    persist_run_audit(state, path)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(events) == 2
    assert events[0]['stage'] == 'payment'
    assert events[1]['event'] == 'run_completed'
    assert events[1]['transaction_id'] == 'PAY-1'
    assert events[1]['duration_ms'] == 2.5
    assert 'PRIVATE RAW TEXT' not in path.read_text()
    assert len(state['audit_logs']) == 1


def test_persistence_appends_runs(tmp_path):
    path = tmp_path / 'audit.jsonl'
    for run_id in ('first', 'second'):
        persist_run_audit({'run_id': run_id, 'status': 'FAILED'}, path)
    assert [json.loads(line)['run_id'] for line in path.read_text().splitlines()] == ['first', 'second']


def test_invalid_event_does_not_append_partial_run(tmp_path):
    path = tmp_path / 'audit.jsonl'
    persist_run_audit({'run_id': 'existing', 'status': 'FAILED'}, path)
    before = path.read_bytes()
    with pytest.raises(TypeError):
        persist_run_audit({'audit_logs': [{'invalid': object()}]}, path)
    assert path.read_bytes() == before


def test_audit_destination_directory_raises(tmp_path):
    with pytest.raises(OSError):
        prepare_audit_file(tmp_path)
