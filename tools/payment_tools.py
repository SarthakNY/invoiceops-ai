import hashlib
import json
import logging
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Callable
from uuid import uuid4

from core.config import APPROVAL_THRESHOLD, DATABASE_PATH, DEFAULT_CURRENCY
from core.schemas import Invoice, PaymentResult

logger = logging.getLogger(__name__)
CENT = Decimal('0.01')


def initialize_payment_tables(conn: sqlite3.Connection) -> None:
    conn.execute('''
        CREATE TABLE IF NOT EXISTS payment_transactions (
            transaction_id TEXT PRIMARY KEY,
            vendor_key TEXT NOT NULL,
            invoice_key TEXT NOT NULL,
            vendor TEXT NOT NULL,
            invoice_id TEXT NOT NULL,
            document_sha256 TEXT NOT NULL UNIQUE,
            financial_fingerprint TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
            currency TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            UNIQUE (vendor_key, invoice_key)
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS payment_events (
            event_id TEXT PRIMARY KEY,
            run_id TEXT,
            invoice_id TEXT,
            vendor TEXT,
            document_sha256 TEXT,
            status TEXT NOT NULL CHECK (status IN ('PAID','FAILED','SKIPPED','DUPLICATE')),
            reason TEXT NOT NULL,
            transaction_id TEXT,
            created_at TEXT NOT NULL
        )
    ''')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connection(db_path: str | Path) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + '?mode=rw'
    return sqlite3.connect(uri, uri=True, timeout=10)


def _identity(value: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _invoice_key(value: str) -> str:
    key = _identity(value)
    match = re.fullmatch(r'(?:inv[\s#-]*)?(\d+)', key)
    return 'inv-' + match.group(1) if match else key


def _decimal_text(value: Decimal) -> str:
    # Exact canonical decimal representation without context-dependent rounding.
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return '0' if value == 0 else text


def financial_fingerprint(invoice: Invoice) -> str:
    groups = defaultdict(Decimal)
    for item in invoice.items:
        if item.item_name is None or item.quantity is None or item.unit_price is None:
            raise ValueError('Missing line-item evidence.')
        groups[(_identity(item.item_name), _decimal_text(item.unit_price))] += item.quantity
    payload = {
        'currency': invoice.currency,
        'amount': _decimal_text(invoice.amount),
        'items': sorted((name, price, _decimal_text(qty)) for (name, price), qty in groups.items()),
        'tax': _decimal_text(invoice.tax_amount if invoice.tax_amount is not None else (
            sum(((i.quantity * i.unit_price).quantize(CENT, rounding=ROUND_HALF_UP) for i in invoice.items), Decimal(0)) * (invoice.tax_rate or Decimal(0))
        ).quantize(CENT, rounding=ROUND_HALF_UP)),
        'shipping': _decimal_text(invoice.shipping or Decimal(0)),
        'discount': _decimal_text(invoice.discount or Decimal(0)),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _insert_event(conn, result: PaymentResult, invoice: Invoice | None,
                  document_sha256: str | None, run_id: str | None) -> None:
    conn.execute('''INSERT INTO payment_events
        (event_id, run_id, invoice_id, vendor, document_sha256, status, reason, transaction_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''', (
        uuid4().hex, run_id, invoice.invoice_id if invoice else None,
        invoice.vendor if invoice else None, document_sha256,
        result.status, result.reason, result.transaction_id, _now(),
    ))


def record_payment_event(result: PaymentResult, invoice: Invoice | None = None,
                         document_sha256: str | None = None, run_id: str | None = None,
                         db_path: str | Path = DATABASE_PATH) -> bool:
    try:
        with closing(_connection(db_path)) as conn, conn:
            _insert_event(conn, result, invoice, document_sha256, run_id)
        return True
    except (sqlite3.Error, OSError):
        logger.exception('Could not persist payment event: %s', result.status)
        return False


def mock_payment(vendor: str, amount: Decimal) -> dict:
    # Local simulation only: no network calls or external side effects.
    return {'status': 'success'}


def _validate_request(invoice: Invoice, document_sha256: str) -> None:
    if not invoice.invoice_id or not invoice.invoice_id.strip() or not invoice.vendor or not invoice.vendor.strip():
        raise ValueError('Missing invoice identity.')
    amount = invoice.amount
    if (amount is None or not amount.is_finite() or amount <= 0
            or amount > Decimal(str(APPROVAL_THRESHOLD)) or amount != amount.quantize(CENT)):
        raise ValueError('Amount is outside the permitted mock-payment range or precision.')
    if invoice.currency != DEFAULT_CURRENCY:
        raise ValueError('Unsupported currency.')
    if not re.fullmatch(r'[a-fA-F0-9]{64}', document_sha256 or ''):
        raise ValueError('Missing or invalid document fingerprint.')
    if not invoice.items:
        raise ValueError('No line items.')
    for item in invoice.items:
        if (not item.item_name or item.quantity is None or item.unit_price is None
                or item.quantity <= 0 or item.quantity != item.quantity.to_integral_value()
                or item.unit_price < 0):
            raise ValueError('Invalid line-item evidence.')


def execute_mock_payment(invoice: Invoice, document_sha256: str,
                         db_path: str | Path = DATABASE_PATH,
                         run_id: str | None = None,
                         payment_fn: Callable | None = None) -> PaymentResult:
    """Internal payment primitive. Call only after payment_node authorizes the invoice."""
    try:
        _validate_request(invoice, document_sha256)
        document_sha256 = document_sha256.lower()
        vendor_key = _identity(invoice.vendor)
        invoice_key = _invoice_key(invoice.invoice_id)
        fingerprint = financial_fingerprint(invoice)
        with closing(_connection(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                # Serialize identity lookup, mock execution, and ledger insertion.
                conn.execute('BEGIN IMMEDIATE')
                prior = conn.execute('''SELECT * FROM payment_transactions
                    WHERE (vendor_key = ? AND invoice_key = ?) OR document_sha256 = ?''',
                    (vendor_key, invoice_key, document_sha256)).fetchall()
                if invoice.revision and invoice.revision.strip():
                    result = PaymentResult(status='SKIPPED', reason='REVISED_INVOICE: manual reconciliation required.')
                elif prior:
                    match = len(prior) == 1 and prior[0]['vendor_key'] == vendor_key and prior[0]['invoice_key'] == invoice_key and prior[0]['financial_fingerprint'] == fingerprint
                    if match:
                        result = PaymentResult(status='DUPLICATE', reason='Invoice already paid; no additional payment executed.',
                                               transaction_id=prior[0]['transaction_id'],
                                               amount=Decimal(prior[0]['amount_cents']) / 100, currency=prior[0]['currency'])
                    else:
                        result = PaymentResult(status='SKIPPED', reason='INVOICE_CONFLICT: previously paid identity or document has different details.')
                else:
                    response = (payment_fn or mock_payment)(invoice.vendor, invoice.amount)
                    if not isinstance(response, dict) or response.get('status') != 'success':
                        result = PaymentResult(status='FAILED', reason='Mock payment did not return success.')
                    else:
                        tx = 'PAY-' + uuid4().hex.upper()
                        conn.execute('''INSERT INTO payment_transactions
                            (transaction_id, vendor_key, invoice_key, vendor, invoice_id, document_sha256,
                             financial_fingerprint, amount_cents, currency, paid_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', (
                            tx, vendor_key, invoice_key, invoice.vendor, invoice.invoice_id, document_sha256,
                            fingerprint, int(invoice.amount * 100), invoice.currency, _now()))
                        result = PaymentResult(status='PAID', reason='Mock payment recorded successfully.',
                                               transaction_id=tx, amount=invoice.amount, currency=invoice.currency)
                _insert_event(conn, result, invoice, document_sha256, run_id)
        if result.status == 'PAID':
            logger.info('Mock paid %s %s to %s; transaction=%s', result.amount, result.currency, invoice.vendor, result.transaction_id)
        return result
    except Exception:
        # The supplied mock must have no external side effects. Any exception rolls back the SQLite transaction.
        logger.exception('Mock payment transaction failed.')
        result = PaymentResult(status='FAILED', reason='Mock payment transaction failed; no committed payment confirmed.')
        record_payment_event(result, invoice, document_sha256, run_id, db_path)
        return result