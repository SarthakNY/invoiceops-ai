import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from agents.approval_agent import policy_decision
from agents.payment_agent import payment_node
from agents.validation_agent import validation_node
from core.schemas import ApprovalDecision, ExtractionResult, Invoice, InvoiceItem, Issue, ReflectionResult
from database.setup_db import initialize_database


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / 'inventory.db'
    initialize_database(path)
    return path


def make_state(db_path, **overrides):
    fields = dict(invoice_id='INV-1001', vendor='Widgets Inc.', invoice_date='2026-01-15',
                  due_date='2026-02-01', currency='USD', amount='5000', items=[
                      InvoiceItem(item_name='WidgetA', quantity=10, unit_price=250),
                      InvoiceItem(item_name='WidgetB', quantity=5, unit_price=500)])
    fields.update(overrides)
    state = {'extraction': ExtractionResult(invoice=Invoice(**fields)), 'raw_text':'Invoice',
             'document_sha256':'a'*64, 'run_id':'run-1', 'status':'PROCESSING'}
    state.update(validation_node(state, db_path=db_path))
    state['approval'] = policy_decision(state)
    state['reflection'] = ReflectionResult(consistent=True, feedback='Consistent.')
    return state


def test_approved_invoice_paid(db_path):
    result = payment_node(make_state(db_path), db_path)
    assert result['status'] == result['payment'].status == 'PAID'
    assert result['payment'].amount == 5000


def test_rejected_invoice_logged(db_path):
    state = make_state(db_path, amount='15000', items=[InvoiceItem(item_name='GadgetX', quantity=20, unit_price=750)])
    with patch('agents.payment_agent.execute_mock_payment') as mock:
        result = payment_node(state, db_path)
        mock.assert_not_called()
    assert result['status'] == 'REJECTED' and result['payment'].status == 'SKIPPED'
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute('SELECT status, reason FROM payment_events').fetchone()
        assert row[0] == 'SKIPPED' and 'GadgetX' in row[1]
        assert conn.execute('SELECT COUNT(*) FROM payment_transactions').fetchone()[0] == 0


def test_review_required_not_paid(db_path):
    state = make_state(db_path, currency='EUR')
    result = payment_node(state, db_path)
    assert result['status'] == 'REVIEW_REQUIRED' and result['payment'].status == 'SKIPPED'


def test_unconfirmed_reflection_not_paid(db_path):
    state = make_state(db_path)
    state['reflection'] = ReflectionResult(consistent=False, feedback='Unconfirmed')
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_forged_approval_cannot_override_validation(db_path):
    state = make_state(db_path, amount='15000', items=[InvoiceItem(item_name='GadgetX', quantity=20, unit_price=750)])
    state['approval'] = ApprovalDecision(decision='APPROVED', reason='Invalid proposal')
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_missing_approval(db_path):
    state = make_state(db_path)
    del state['approval']
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_missing_financial_evidence(db_path):
    state = make_state(db_path)
    state['validation'].expected_total = None
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_missing_document_hash(db_path):
    state = make_state(db_path)
    del state['document_sha256']
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_unresolved_extraction_issue(db_path):
    state = make_state(db_path)
    state['extraction'].issues.append(Issue(code='TEST', message='Unverified evidence', severity='REVIEW'))
    assert payment_node(state, db_path)['payment'].status == 'SKIPPED'


def test_stale_inventory_blocked(db_path):
    state = make_state(db_path)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE inventory SET stock = 0 WHERE item = 'WidgetA'")
    assert payment_node(state, db_path)['status'] == 'REVIEW_REQUIRED'


def test_duplicate_not_paid_twice(db_path):
    state = make_state(db_path)
    first = payment_node(state, db_path)
    second = payment_node(state, db_path)
    assert second['status'] == 'DUPLICATE'
    assert second['payment'].transaction_id == first['payment'].transaction_id


def test_revision_held(db_path):
    state = make_state(db_path, revision='R1')
    result = payment_node(state, db_path)
    assert result['status'] == 'REVIEW_REQUIRED'
    assert 'REVISED_INVOICE' in result['payment'].reason


def test_database_unavailable(db_path):
    state = make_state(db_path)
    db_path.unlink()
    assert payment_node(state, db_path)['status'] == 'FAILED'