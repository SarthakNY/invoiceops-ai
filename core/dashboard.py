import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from core.audit import persist_run_audit, prepare_audit_file
from core.config import DATABASE_PATH, LOG_FILE, SUPPORTED_FORMATS
from core.reporting import TERMINAL_STATUSES, batch_report, invoice_report
from main import check_destinations, initialize_database, run_invoice

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_BATCH_BYTES = 50 * 1024 * 1024
MAX_FILES = 50


@dataclass(frozen=True)
class UploadedInvoice:
    name: str
    content: bytes


def ledger_paths(shared: bool = False) -> tuple[Path, Path]:
    if shared:
        return Path(DATABASE_PATH), Path(LOG_FILE)
    directory = Path(LOG_FILE).parent / 'dashboard_demo'
    return directory / 'inventory.db', directory / 'processing.jsonl'


def upload_name(name: str) -> str:
    # The original name is only a display label, never a filesystem destination.
    return name.replace('\\', '/').rsplit('/', 1)[-1]


def validate_inputs(samples: list[Path], uploads: list[UploadedInvoice]) -> None:
    count = len(samples) + len(uploads)
    if not 1 <= count <= MAX_FILES:
        raise ValueError(f'Select between 1 and {MAX_FILES} invoices.')
    for path in samples:
        if path.suffix.lower() not in SUPPORTED_FORMATS or not path.is_file():
            raise ValueError(f'Invalid sample invoice: {path.name}')
    total = 0
    for upload in uploads:
        if Path(upload_name(upload.name)).suffix.lower() not in SUPPORTED_FORMATS:
            raise ValueError('Unsupported upload format.')
        size = len(upload.content)
        if not 0 < size <= MAX_UPLOAD_BYTES:
            raise ValueError('Each upload must contain 1 byte to 10 MiB.')
        total += size
    if total > MAX_BATCH_BYTES:
        raise ValueError('Total uploaded content exceeds 50 MiB.')


def process_invoices(
    samples: list[Path],
    uploads: list[UploadedInvoice],
    *,
    db_path: Path,
    log_file: Path,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Run the existing graph once per selected file; do not retry payments."""
    requested = len(samples) + len(uploads)
    reports: list[dict] = []
    errors: list[str] = []
    db_path, log_file = Path(db_path), Path(log_file)
    try:
        validate_inputs(samples, uploads)
        check_destinations(samples, db_path, log_file)
        prepare_audit_file(log_file)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_database(db_path)
    except Exception as exc:
        return batch_report([], requested, errors=[f'Setup failed: {exc}'])

    try:
        with TemporaryDirectory(prefix='invoiceops-ui-') as directory:
            jobs = [(path, path.name) for path in samples]
            for index, upload in enumerate(uploads):
                name = upload_name(upload.name)
                path = Path(directory) / f'upload_{index:03d}{Path(name).suffix.lower()}'
                path.write_bytes(upload.content)
                jobs.append((path, name))

            for path, name in jobs:
                try:
                    if on_progress:
                        on_progress(len(reports), requested, name)
                    state = run_invoice(path, db_path=db_path)
                    report = invoice_report(state)
                    if report['status'] not in TERMINAL_STATUSES:
                        raise ValueError('Workflow returned a nonterminal status.')
                    # Do not expose a temporary absolute path in downloadable reports.
                    report['invoice_path'] = name
                except Exception as exc:
                    logger.exception('Unexpected dashboard workflow failure')
                    errors.append(f'Workflow failed for {name}: {type(exc).__name__}. '
                                  'Inspect SQLite before retrying; payment outcome may be unknown.')
                    break
                reports.append(report)
                try:
                    persist_run_audit(state, log_file)
                except (OSError, ValueError, TypeError) as exc:
                    errors.append(f'Audit persistence failed for {name}: {exc}. '
                                  'Payment status is preserved; remaining invoices not processed.')
                    break
                if on_progress:
                    on_progress(len(reports), requested, name)
    except Exception as exc:
        # Includes temporary file preparation/cleanup failure. Preserve completed results.
        errors.append(f'Dashboard execution interrupted: {type(exc).__name__}. '
                      'Inspect the ledger before retrying.')
        logger.exception('Dashboard execution interrupted')
    return batch_report(reports, requested, errors=errors)


def ledger_snapshot(db_path: Path, limit: int = 100) -> dict:
    """Read recent payment history and all-time totals without creating a database."""
    path = Path(db_path)
    empty = {'inventory': [], 'transactions': [], 'events': [], 'totals': [], 'transaction_count': 0, 'event_count': 0}
    if not path.exists():
        return empty
    if not 1 <= limit <= 1000:
        raise ValueError('History limit must be between 1 and 1000.')
    uri = path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        def query(sql, args=()):
            return [dict(row) for row in conn.execute(sql, args).fetchall()]
        inventory = query('SELECT item, stock FROM inventory ORDER BY item')
        transactions = query('SELECT transaction_id, invoice_id, vendor, amount_cents, currency, paid_at '
                             'FROM payment_transactions ORDER BY paid_at DESC, transaction_id LIMIT ?', (limit,))
        events = query('SELECT run_id, invoice_id, vendor, status, reason, transaction_id, created_at '
                       'FROM payment_events ORDER BY created_at DESC, event_id LIMIT ?', (limit,))
        totals = query('SELECT currency, SUM(amount_cents) AS amount_cents '
                       'FROM payment_transactions GROUP BY currency ORDER BY currency')
        transaction_count = conn.execute('SELECT COUNT(*) FROM payment_transactions').fetchone()[0]
        event_count = conn.execute('SELECT COUNT(*) FROM payment_events').fetchone()[0]
    for row in transactions + totals:
        row['amount'] = format(Decimal(row.pop('amount_cents')) / 100, '.2f')
    return {'inventory': inventory, 'transactions': transactions, 'events': events,
            'totals': totals, 'transaction_count': transaction_count, 'event_count': event_count}
