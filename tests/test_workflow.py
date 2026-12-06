import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from unittest.mock import Mock

import pytest

from core import workflow
from core.schemas import (
    ApprovalDecision, ExtractionResult, Invoice, InvoiceItem,
    Issue, PaymentResult, ReflectionResult, ValidationResult,
)
from database.setup_db import initialize_database


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / 'inventory.db'
    initialize_database(path)
    return path


@pytest.fixture
def fake_ingestion(monkeypatch):
    def extract(state, llm=None):
        name = state['invoice_path']
        invalid = 'invalid' in name
        revision = 'R1' if 'revision' in name else None
        invoice = Invoice(
            invoice_id='INV-TEST-BAD' if invalid else 'INV-TEST',
            vendor='Test Vendor', currency='USD',
            invoice_date='2026-01-15', due_date='2026-02-01',
            revision=revision,
            amount=15000 if invalid else 5000,
            items=[InvoiceItem(item_name='GadgetX', quantity=20, unit_price=750)]
            if invalid else [
                InvoiceItem(item_name='WidgetA', quantity=10, unit_price=250),
                InvoiceItem(item_name='WidgetB', quantity=5, unit_price=500),
            ],
        )
        return {'extraction': ExtractionResult(invoice=invoice), 'status': 'PROCESSING',
                'document_sha256': sha256(name.encode()).hexdigest(), 'raw_text': 'test fixture'}
    monkeypatch.setattr(workflow, 'ingestion_node', extract)
    # Use deterministic validation for these graph tests, retaining real SQLite queries.
    real_validation = workflow.validation_node
    monkeypatch.setattr(workflow, 'validation_node',
                        lambda state, llm, db_path: real_validation(state, db_path=db_path))

    def approve(state, llm=None):
        from agents.approval_agent import policy_decision
        decision = policy_decision(state)
        return {'approval': decision, 'reflection': ReflectionResult(consistent=True, feedback='Test fixture'),
                'reflection_attempts': 1, 'status': {'APPROVED': 'PROCESSING', 'REJECTED': 'REJECTED',
                                                       'REVIEW_REQUIRED': 'REVIEW_REQUIRED'}[decision.decision]}
    monkeypatch.setattr(workflow, 'approval_node', approve)


def run(path, db_path):
    return workflow.run_invoice(path, llm=Mock(), db_path=db_path)


def stages(state):
    return [event['stage'] for event in state['audit_logs']]


def count_rows(db_path, table):
    assert table in {'payment_transactions', 'payment_events'}
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


def test_approved_graph_path(fake_ingestion, db_path):
    state = run('valid.txt', db_path)
    assert state['status'] == 'PAID'
    assert state['payment'].status == 'PAID'
    assert stages(state) == ['ingestion', 'validation', 'approval', 'payment']
    assert count_rows(db_path, 'payment_transactions') == 1


def test_rejected_graph_path(fake_ingestion, db_path):
    state = run('invalid.txt', db_path)
    assert state['status'] == 'REJECTED'
    assert state['payment'].status == 'SKIPPED'
    assert count_rows(db_path, 'payment_transactions') == 0
    assert count_rows(db_path, 'payment_events') == 1


def test_duplicate_graph_path(fake_ingestion, db_path):
    first = run('valid.txt', db_path)
    second = run('valid.txt', db_path)
    assert first['status'] == 'PAID'
    assert second['status'] == 'DUPLICATE'
    assert first['payment'].transaction_id == second['payment'].transaction_id
    assert first['run_id'] != second['run_id']
    assert count_rows(db_path, 'payment_transactions') == 1
    assert count_rows(db_path, 'payment_events') == 2


def test_revision_is_held(fake_ingestion, db_path):
    state = run('revision.txt', db_path)
    assert state['status'] == 'REVIEW_REQUIRED'
    assert state['payment'].status == 'SKIPPED'
    assert count_rows(db_path, 'payment_transactions') == 0


def test_ingestion_failure_stops_workflow(monkeypatch, db_path):
    monkeypatch.setattr(workflow, 'ingestion_node', Mock(return_value={
        'extraction': ExtractionResult(issues=[Issue(code='READ_FAILED', message='Unreadable', severity='ERROR')]),
        'status': 'FAILED',
    }))
    forbidden = Mock(side_effect=AssertionError('Must not execute'))
    monkeypatch.setattr(workflow, 'validation_node', forbidden)
    monkeypatch.setattr(workflow, 'payment_node', forbidden)
    state = run('missing.txt', db_path)
    assert state['status'] == 'FAILED'
    assert state['payment'].status == 'SKIPPED'
    assert stages(state) == ['ingestion', 'failure']
    forbidden.assert_not_called()
    assert count_rows(db_path, 'payment_events') == 1


def test_incomplete_validation_stops_workflow(fake_ingestion, monkeypatch, db_path):
    monkeypatch.setattr(workflow, 'validation_node', Mock(return_value={
        'validation': ValidationResult(completed=False), 'status': 'FAILED',
    }))
    forbidden = Mock()
    monkeypatch.setattr(workflow, 'approval_node', forbidden)
    monkeypatch.setattr(workflow, 'payment_node', forbidden)
    state = run('valid.txt', db_path)
    assert state['status'] == 'FAILED'
    assert stages(state) == ['ingestion', 'validation', 'failure']
    forbidden.assert_not_called()


def test_approval_exception_stops_payment(fake_ingestion, monkeypatch, db_path):
    monkeypatch.setattr(workflow, 'approval_node', Mock(side_effect=RuntimeError('failure')))
    forbidden = Mock()
    monkeypatch.setattr(workflow, 'payment_node', forbidden)
    state = run('valid.txt', db_path)
    assert state['status'] == 'FAILED'
    assert stages(state) == ['ingestion', 'validation', 'approval', 'failure']
    assert state['audit_logs'][2]['error_type'] == 'RuntimeError'
    forbidden.assert_not_called()


def test_payment_exception_not_retried(fake_ingestion, monkeypatch, db_path):
    pay = Mock(side_effect=RuntimeError('failure'))
    monkeypatch.setattr(workflow, 'payment_node', pay)
    state = run('valid.txt', db_path)
    assert state['status'] == 'FAILED'
    assert state['payment'].status == 'FAILED'
    assert 'reconcile ledger' in state['payment'].reason
    pay.assert_called_once()
    assert stages(state)[-2:] == ['payment', 'failure']


def test_handled_payment_failure_not_logged_twice(fake_ingestion, monkeypatch, db_path):
    monkeypatch.setattr(workflow, 'payment_node', Mock(return_value={
        'payment': PaymentResult(status='FAILED', reason='Handled failure'), 'status': 'FAILED',
    }))
    state = run('valid.txt', db_path)
    assert state['status'] == 'FAILED'
    assert stages(state) == ['ingestion', 'validation', 'approval', 'payment']


def test_audit_events_json_serializable(fake_ingestion, db_path):
    state = run('valid.txt', db_path)
    events = state['audit_logs']
    json.dumps(events)
    assert all(event['run_id'] == state['run_id'] for event in events)
    assert all(event['duration_ms'] >= 0 for event in events)
    assert all(event['timestamp'].endswith('+00:00') for event in events)
    assert all('raw_text' not in event for event in events)
    assert events[-1]['transaction_id'] == state['payment'].transaction_id


def test_review_path(fake_ingestion, monkeypatch, db_path):
    monkeypatch.setattr(workflow, 'approval_node', Mock(return_value={
        'approval': ApprovalDecision(decision='REVIEW_REQUIRED', reason='Unconfirmed reflection'),
        'reflection': ReflectionResult(consistent=False, feedback='Unconfirmed'),
        'reflection_attempts': 2, 'status': 'REVIEW_REQUIRED',
    }))
    state = run('valid.txt', db_path)
    assert state['status'] == 'REVIEW_REQUIRED'
    assert state['payment'].status == 'SKIPPED'
    assert count_rows(db_path, 'payment_transactions') == 0
    assert count_rows(db_path, 'payment_events') == 1