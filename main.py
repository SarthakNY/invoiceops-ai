import argparse
import json
import logging
import sys
from pathlib import Path

from core.audit import persist_run_audit, prepare_audit_file
from core.config import DATABASE_PATH, INVOICE_DIR, LOG_FILE, SUPPORTED_FORMATS
from core.reporting import batch_report, exit_code, invoice_report, render_text

logger = logging.getLogger(__name__)


def run_invoice(path, *, db_path):
    from core.workflow import run_invoice as execute
    return execute(path, db_path=db_path)


def initialize_database(path):
    from database.setup_db import initialize_database as initialize
    initialize(path)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='InvoiceOps: local invoice processing (mock payments only).')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--invoice_path', '--invoice-path', dest='invoice_path', type=Path)
    mode.add_argument('--batch', action='store_true', help='Process supported files in the invoice directory.')
    parser.add_argument('--batch-dir', type=Path, default=None)
    parser.add_argument('--db-path', type=Path, default=DATABASE_PATH)
    parser.add_argument('--log-file', type=Path, default=LOG_FILE)
    parser.add_argument('--json', action='store_true', dest='json_output', help='Emit a JSON report to stdout.')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args(argv)
    if args.batch_dir is not None and not args.batch:
        parser.error('--batch-dir requires --batch')
    return args


def discover_invoices(directory: Path) -> list[Path]:
    return sorted((path for path in directory.iterdir()
                   if path.is_file() and path.suffix.lower() in SUPPORTED_FORMATS),
                  key=lambda path: (path.name.casefold(), path.name))


def check_destinations(paths: list[Path], db_path: Path, log_file: Path) -> None:
    # Protect inputs and keep the SQLite database separate from JSONL output.
    # Resolve symlinks and also check existing hard links.
    def same_file(left, right):
        return left.resolve() == right.resolve() or (
            left.exists() and right.exists() and left.samefile(right))
    if same_file(db_path, log_file):
        raise ValueError('Database and audit destinations must be different files.')
    if any(same_file(path, dest) for path in paths for dest in (db_path, log_file)):
        raise ValueError('Database and audit destinations must not overwrite an invoice.')


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format='%(levelname)s | %(name)s | %(message)s', stream=sys.stderr)
    reports = []
    errors = []
    paths = []
    try:
        paths = (discover_invoices(args.batch_dir or INVOICE_DIR) if args.batch
                 else [args.invoice_path])
        if not paths:
            raise ValueError('No supported invoice files found.')
        check_destinations(paths, args.db_path, args.log_file)
        prepare_audit_file(args.log_file)
        args.db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_database(args.db_path)
    except Exception as exc:
        errors.append(f'Setup failed: {exc}')
    else:
        for path in paths:
            try:
                state = run_invoice(path, db_path=args.db_path)
                report = invoice_report(state)
                if report['status'] not in {'PAID', 'REJECTED', 'REVIEW_REQUIRED', 'DUPLICATE', 'FAILED'}:
                    raise ValueError('Workflow returned a nonterminal status.')
            except Exception as exc:
                logger.exception('Unexpected workflow error for %s', path)
                errors.append(f'Workflow failed for {path}: {type(exc).__name__}. '
                              'Payment outcome may be unknown; inspect SQLite before retrying.')
                # Do not retry or continue after an unexpected workflow exception.
                break
            reports.append(report)
            try:
                persist_run_audit(state, args.log_file)
            except (OSError, ValueError, TypeError) as exc:
                # Preserve the real workflow outcome; a payment may already be committed.
                errors.append(f'Audit persistence failed for {path}: {exc}. '
                              'Inspect SQLite before retrying; remaining invoices not processed.')
                break
    summary = batch_report(reports, len(paths), errors=errors)
    if args.json_output:
        print(json.dumps(summary, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        print(render_text(summary))
    return exit_code(summary)


if __name__ == '__main__':
    raise SystemExit(main())
