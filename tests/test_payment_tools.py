import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from unittest.mock import Mock

import pytest

from core.schemas import Invoice, InvoiceItem
from database.setup_db import initialize_database
from tools.payment_tools import execute_mock_payment, financial_fingerprint


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / 'inventory.db'
    initialize_database(path)
    return path


def invoice(**overrides):
    values = dict(invoice_id='INV-1001', vendor='Widgets Inc.', currency='USD', amount='2500',
                  items=[InvoiceItem(item_name='WidgetA', quantity=10, unit_price=250)])
    values.update(overrides)
    return Invoice(**values)


def count(path, table='payment_transactions'):
    with closing(sqlite3.connect(path)) as conn:
        # Table names are fixed by the tests, not user input.
        return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


def test_success(db_path):
    mock = Mock(return_value={'status': 'success'})
    result = execute_mock_payment(invoice(), 'a'*64, db_path, payment_fn=mock)
    assert result.status == 'PAID'
    assert result.transaction_id.startswith('PAY-')
    assert result.amount == Decimal('2500')
    mock.assert_called_once_with('Widgets Inc.', Decimal('2500'))
    assert count(db_path) == count(db_path, 'payment_events') == 1


def test_identical_document_duplicate(db_path):
    mock = Mock(return_value={'status': 'success'})
    a = execute_mock_payment(invoice(), 'a'*64, db_path, payment_fn=mock)
    b = execute_mock_payment(invoice(), 'a'*64, db_path, payment_fn=mock)
    assert a.status == 'PAID' and b.status == 'DUPLICATE'
    assert a.transaction_id == b.transaction_id
    assert mock.call_count == 1
    assert count(db_path) == 1 and count(db_path, 'payment_events') == 2


def test_cross_format_duplicate(db_path):
    a = execute_mock_payment(invoice(), 'a'*64, db_path)
    b = execute_mock_payment(invoice(invoice_id='INV 1001', vendor=' widgets inc. ', amount='2500.00'), 'b'*64, db_path)
    assert a.status == 'PAID' and b.status == 'DUPLICATE'
    assert count(db_path) == 1


def test_identity_conflict(db_path):
    execute_mock_payment(invoice(), 'a'*64, db_path)
    mock = Mock()
    other = invoice(amount='3000', items=[InvoiceItem(item_name='WidgetA', quantity=12, unit_price=250)])
    result = execute_mock_payment(other, 'b'*64, db_path, payment_fn=mock)
    assert result.status == 'SKIPPED' and 'INVOICE_CONFLICT' in result.reason
    mock.assert_not_called()
    assert count(db_path) == 1


def test_same_hash_different_identity(db_path):
    execute_mock_payment(invoice(), 'a'*64, db_path)
    result = execute_mock_payment(invoice(invoice_id='INV-OTHER'), 'a'*64, db_path)
    assert result.status == 'SKIPPED'
    assert count(db_path) == 1


def test_revised_invoice_first_seen(db_path):
    mock = Mock()
    result = execute_mock_payment(invoice(revision='R1'), 'b'*64, db_path, payment_fn=mock)
    assert result.status == 'SKIPPED' and 'REVISED_INVOICE' in result.reason
    mock.assert_not_called()
    assert count(db_path) == 0


def test_revised_invoice_after_payment(db_path):
    execute_mock_payment(invoice(), 'a'*64, db_path)
    result = execute_mock_payment(invoice(revision='R1'), 'b'*64, db_path)
    assert result.status == 'SKIPPED'
    assert count(db_path) == 1


def test_mock_failure_and_retry(db_path):
    failed = execute_mock_payment(invoice(), 'a'*64, db_path, payment_fn=lambda *_: {'status': 'failure'})
    assert failed.status == 'FAILED' and count(db_path) == 0
    assert execute_mock_payment(invoice(), 'a'*64, db_path).status == 'PAID'
    assert count(db_path) == 1 and count(db_path, 'payment_events') == 2


def test_mock_exception_rolls_back(db_path):
    mock = Mock(side_effect=RuntimeError('Mock error'))
    result = execute_mock_payment(invoice(), 'a'*64, db_path, payment_fn=mock)
    assert result.status == 'FAILED' and count(db_path) == 0
    assert count(db_path, 'payment_events') == 1


def test_missing_database(tmp_path):
    path = tmp_path / 'missing.db'
    assert execute_mock_payment(invoice(), 'a'*64, path).status == 'FAILED'
    assert not path.exists()


@pytest.mark.parametrize('overrides', [{'amount':'0'}, {'amount':'2500.001'}, {'currency':'EUR'}, {'amount':'10000.01'}])
def test_invalid_request(db_path, overrides):
    mock = Mock()
    result = execute_mock_payment(invoice(**overrides), 'a'*64, db_path, payment_fn=mock)
    assert result.status == 'FAILED'
    mock.assert_not_called()
    assert count(db_path) == 0


def test_concurrent_duplicate(db_path):
    mock = Mock(return_value={'status': 'success'})
    def pay(i):
        return execute_mock_payment(invoice(), str(i)*64, db_path, payment_fn=mock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pay, [1, 2]))
    assert {r.status for r in results} == {'PAID', 'DUPLICATE'}
    assert mock.call_count == 1 and count(db_path) == 1


def test_fingerprint_ignores_optional_line_totals_and_order():
    first = invoice(items=[InvoiceItem(item_name='WidgetA', quantity=5, unit_price=250), InvoiceItem(item_name='WidgetA', quantity=5, unit_price=250)])
    second = invoice(items=[InvoiceItem(item_name='WidgetA', quantity=10, unit_price='250.00', line_total=2500)], tax_amount=0)
    assert financial_fingerprint(first) == financial_fingerprint(second)


def test_initialization_preserves_payments_and_inventory(db_path):
    execute_mock_payment(invoice(), 'a'*64, db_path)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE inventory SET stock = 12 WHERE item = 'WidgetA'")
    initialize_database(db_path)
    assert count(db_path) == 1
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT stock FROM inventory WHERE item = 'WidgetA'").fetchone()[0] == 12