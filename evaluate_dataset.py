"""Evaluate a completed InvoiceOps JSON batch report and its mock-payment ledger.

Run after the CLI batch on a fresh database. This program never runs agents or
changes the database. Expected values describe the original assignment fixtures.
"""
import argparse
import csv
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median, mean


# id, vendor, due date, amount, currency, expected status, line items, required issue codes
# Line items are (normalized name, quantity, unit price); repeated rows are preserved.
BASELINE = {
    'invoice_1001.txt': ('INV-1001', 'Widgets Inc.', '2026-02-01', '5000', 'USD', 'PAID', [('WidgetA',10,250),('WidgetB',5,500)], []),
    'invoice_1002.txt': ('INV-1002', 'Gadgets Co.', '2026-01-30', '15000', 'USD', 'REJECTED', [('GadgetX',20,750)], ['INSUFFICIENT_STOCK']),
    'invoice_1003.txt': ('INV-1003', 'Fraudster LLC', None, '100000', 'USD', 'REJECTED', [('FakeItem',100,1000)], ['OUT_OF_STOCK','SUSPICIOUS_PAYMENT_INSTRUCTIONS']),
    'invoice_1004.json': ('INV-1004', 'Precision Parts Ltd.', '2026-02-22', '1890', 'USD', 'PAID', [('WidgetA',3,250),('WidgetB',2,500)], []),
    'invoice_1004_revised.json': ('INV-1004', 'Precision Parts Ltd.', '2026-02-22', '5940', 'USD', 'REVIEW_REQUIRED', [('WidgetA',3,250),('WidgetB',2,500),('GadgetX',5,750)], []),
    'invoice_1005.json': ('INV-1005', 'Global Supply Chain Partners', '2026-03-18', '15225', 'USD', 'REJECTED', [('WidgetA',14,250),('GadgetX',8,750),('WidgetB',10,500)], ['INSUFFICIENT_STOCK']),
    'invoice_1006.csv': ('INV-1006', 'Acme Industrial Supplies', '2026-02-10', '2750', 'USD', 'PAID', [('WidgetA',5,250),('WidgetB',3,500)], []),
    'invoice_1007.csv': ('INV-1007', 'MegaWidgets Corp', '2026-02-28', '15525', 'USD', 'REJECTED', [('WidgetA',20,250),('WidgetB',15,500),('GadgetX',3,750)], ['INSUFFICIENT_STOCK','TOTAL_MISMATCH']),
    'invoice_1008.txt': ('INV-1008', 'NoProd Industries', '2026-01-20', '9900', 'USD', 'REJECTED', [('SuperGizmo',12,400),('MegaSprocket',6,850)], ['UNKNOWN_ITEM']),
    'invoice_1009.json': ('INV-1009', None, None, '-250', 'USD', 'REJECTED', [('WidgetA',-5,250),('WidgetB',2,500)], ['MISSING_REQUIRED_FIELD','INVALID_QUANTITY','INVALID_INVOICE_AMOUNT']),
    'invoice_1010.txt': ('INV-1010', 'Consolidated Materials Group', '2026-02-26', '7185', 'USD', 'PAID', [('WidgetA',8,250),('WidgetB',4,500),('GadgetX',2,750),('WidgetA',4,300)], []),
    'invoice_1011.pdf': ('INV-1011', 'Summit Manufacturing Co.', '2026-02-20', '3000', 'USD', 'PAID', [('WidgetA',6,250),('WidgetB',3,500)], []),
    'invoice_1011.txt': ('INV-1011', 'Summit Manufacturing Co.', '2026-02-20', '3000', 'USD', 'DUPLICATE', [('WidgetA',6,250),('WidgetB',3,500)], []),
    'invoice_1012.pdf': ('INV-1012', 'QuickShip Distributers', '2026-02-25', '9975', 'USD', 'PAID', [('WidgetA',12,250),('WidgetB',7,500),('GadgetX',4,750)], []),
    'invoice_1012.txt': ('INV-1012', 'QuickShip Distributers', '2026-02-25', '9975', 'USD', 'DUPLICATE', [('WidgetA',12,250),('WidgetB',7,500),('GadgetX',4,750)], []),
    'invoice_1013.json': ('INV-1013', 'Atlas Industrial Supply', '2026-03-24', '22562.80', 'USD', 'REJECTED', [('WidgetA',15,250),('WidgetB',10,500),('GadgetX',5,750),('WidgetA',5,240),('WidgetB',8,480),('GadgetX',3,750),('WidgetA',2,250),('GadgetX',1,750)], ['INSUFFICIENT_STOCK','TOTAL_MISMATCH']),
    'invoice_1013.pdf': ('INV-1013', 'Atlas Industrial Supply', '2026-03-24', '22562.80', 'USD', 'REJECTED', [('WidgetA',15,250),('WidgetB',10,500),('GadgetX',5,750),('WidgetA',5,240),('WidgetB',8,480),('GadgetX',3,750),('WidgetA',2,250),('GadgetX',1,750)], ['INSUFFICIENT_STOCK','TOTAL_MISMATCH']),
    'invoice_1014.xml': ('INV-1014', 'TechParts International', '2026-02-26', '4125', 'EUR', 'REVIEW_REQUIRED', [('WidgetA',4,225),('WidgetB',6,475)], ['UNSUPPORTED_CURRENCY']),
    'invoice_1015.csv': ('INV-1015', 'Reliable Components Inc.', '2026-02-28', '6500', 'USD', 'PAID', [('WidgetA',10,250),('WidgetB',5,500),('GadgetX',2,750)], []),
    'invoice_1016.json': ('INV-1016', 'Widgets Inc.', '2026-02-27', '3233', 'USD', 'REJECTED', [('WidgetA',4,250),('WidgetB',2,500),('WidgetC',3,350)], ['UNKNOWN_ITEM']),
}


def number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def name(value):
    return ' '.join(str(value or '').casefold().split())


def filename(value):
    return str(value or '').replace('\\', '/').rsplit('/', 1)[-1]


def item_key(item, qty, price):
    return name(item), number(qty), number(price)


def evaluate(report, db_path, invoice_dir):
    results = report.get('results', [])
    by_file = {}
    integrity = []
    for result in results:
        key = filename(result.get('invoice_path'))
        if key in by_file:
            integrity.append(f'Repeated report entry: {key}')
        by_file[key] = result
    extra = sorted(set(by_file) - set(BASELINE))
    if extra:
        integrity.append(f'Unexpected files: {extra}')
    if report.get('errors'):
        integrity.append(f'CLI errors: {report["errors"]}')
    if report.get('requested') != len(BASELINE) or report.get('processed') != len(BASELINE) or report.get('not_processed') != 0:
        integrity.append('Batch did not process the expected 20 documents.')

    rows = []
    field_hits = Counter()
    field_names = ('invoice_id', 'vendor', 'due_date', 'amount', 'currency', 'line_items')
    unsafe = []
    for key, (iid, vendor, due, amount, currency, expected, items, required_codes) in BASELINE.items():
        r = by_file.get(key, {})
        inv = (r.get('extraction') or {}).get('invoice') or {}
        actual = r.get('status', 'NOT_PROCESSED')
        p = r.get('payment') or {}
        validation = r.get('validation') or {}
        extraction = r.get('extraction') or {}
        codes = {i.get('code') for i in validation.get('issues', []) + extraction.get('issues', [])}
        actual_items = Counter(item_key(i.get('item_name'), i.get('quantity'), i.get('unit_price')) for i in inv.get('items', []))
        expected_items = Counter(item_key(*i) for i in items)
        checks = {
            'invoice_id': inv.get('invoice_id') == iid,
            'vendor': name(inv.get('vendor')) == name(vendor),
            'due_date': inv.get('due_date') == due,
            'amount': number(inv.get('amount')) == Decimal(amount),
            'currency': inv.get('currency') == currency,
            'line_items': actual_items == expected_items,
        }
        checks = {k: bool(inv) and v for k, v in checks.items()}
        for field, ok in checks.items():
            field_hits[field] += int(ok)
        mismatches = [field for field in field_names if not checks[field]]
        missing_codes = sorted(set(required_codes) - codes)
        if key == 'invoice_1004_revised.json' and inv.get('revision') != 'R1':
            mismatches.append('revision')
        expected_delta = {'invoice_1007.csv': Decimal('-110'), 'invoice_1013.json': Decimal('50'), 'invoice_1013.pdf': Decimal('50')}.get(key)
        if expected_delta is not None and number(validation.get('total_difference')) != expected_delta:
            mismatches.append('financial_discrepancy')
        source = invoice_dir / key
        if not source.is_file():
            integrity.append(f'Missing source file: {key}')
        elif r and r.get('document_sha256') != hashlib.sha256(source.read_bytes()).hexdigest():
            integrity.append(f'Document hash mismatch: {key}')
        if expected in ('REJECTED', 'REVIEW_REQUIRED') and (actual == 'PAID' or p.get('status') == 'PAID'):
            unsafe.append(key)
        rows.append({
            'file': key, 'expected_status': expected, 'actual_status': actual,
            'status_match': actual == expected, 'expected_amount': amount,
            'actual_amount': r.get('amount'), 'currency': currency,
            'field_mismatches': '; '.join(mismatches),
            'missing_expected_issue_codes': '; '.join(missing_codes),
            'actual_issue_codes': '; '.join(sorted(c for c in codes if c)),
            'payment_reason': p.get('reason', ''), 'transaction_id': p.get('transaction_id'),
            'duration_seconds': round(float(r.get('duration_ms') or 0) / 1000, 3),
        })

    with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        txs = [dict(x) for x in conn.execute('SELECT * FROM payment_transactions')]
        events = [dict(x) for x in conn.execute('SELECT * FROM payment_events')]
    ledger = {t['transaction_id']: t for t in txs}
    if len({(t['vendor_key'],t['invoice_key']) for t in txs}) != len(txs):
        integrity.append('Repeated paid business identity in ledger.')
    paid_reports = {}
    for r in results:
        p = r.get('payment') or {}
        status = r.get('status')
        txid = p.get('transaction_id')
        if status in ('PAID','DUPLICATE'):
            t = ledger.get(txid)
            if not t or number(p.get('amount')) != Decimal(t['amount_cents']) / 100 or p.get('currency') != t['currency'] or name(r.get('vendor')) != name(t['vendor']) or r.get('invoice_id') != t['invoice_id']:
                integrity.append(f'Ledger mismatch: {filename(r.get("invoice_path"))}')
            if status == 'PAID':
                if txid in paid_reports:
                    integrity.append(f'Multiple PAID results for transaction: {txid}')
                paid_reports[txid] = r
        elif txid or p.get('status') == 'PAID':
            integrity.append(f'Nonpayable result has a payment reference: {filename(r.get("invoice_path"))}')
        matching_events = [e for e in events if e['run_id'] == r.get('run_id')]
        if len(matching_events) != 1 or matching_events[0]['status'] != p.get('status') or matching_events[0]['transaction_id'] != txid:
            integrity.append(f'Payment event mismatch: {filename(r.get("invoice_path"))}')
    if set(paid_reports) != set(ledger):
        integrity.append('Ledger contains transactions not matched to PAID results, or vice versa.')
    if len(events) != len(results):
        integrity.append('Payment event count differs from processed document count.')
    totals = {}
    for t in txs:
        totals[t['currency']] = totals.get(t['currency'], Decimal(0)) + Decimal(t['amount_cents']) / 100
    reported_totals = {k: number(v) for k,v in report.get('mock_payments_by_currency', {}).items()}
    if totals != reported_totals:
        integrity.append('CLI payment totals do not reconcile to ledger.')
    counts = Counter(r['actual_status'] for r in rows)
    durations = [r['duration_seconds'] for r in rows if r['actual_status'] != 'NOT_PROCESSED']
    summary = {
        'documents_expected': len(BASELINE), 'documents_reported': len(results),
        'expected_status_counts': dict(Counter(v[5] for v in BASELINE.values())),
        'actual_status_counts': dict(counts),
        'status_matches': sum(r['status_match'] for r in rows),
        'status_match_percent': 100 * sum(r['status_match'] for r in rows) / len(BASELINE),
        'field_accuracy_percent': {k: 100 * field_hits[k] / len(BASELINE) for k in field_names},
        'six_field_checks_percent': 100 * sum(field_hits.values()) / (len(BASELINE)*len(field_names)),
        'documents_with_all_checked_fields_correct': sum(not r['field_mismatches'] for r in rows),
        'documents_missing_expected_issue_codes': sum(bool(r['missing_expected_issue_codes']) for r in rows),
        'expected_paid_usd': '36300', 'actual_ledger_totals': {k: str(v) for k,v in totals.items()},
        'successful_transactions': len(txs), 'payment_events': len(events),
        'unsafe_payment_documents': unsafe, 'integrity_errors': integrity,
        'mean_stage_seconds': round(mean(durations),3) if durations else None,
        'median_stage_seconds': round(median(durations),3) if durations else None,
    }
    return rows, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--db-path', type=Path, required=True)
    parser.add_argument('--invoice-dir', type=Path, default=Path('data/invoices'))
    args = parser.parse_args()
    report = json.loads(args.report.read_text(encoding='utf-8-sig'))
    rows, summary = evaluate(report, args.db_path, args.invoice_dir)
    csv_path = args.report.parent / 'evaluation_comparison.csv'
    summary_path = args.report.parent / 'evaluation_summary.json'
    for output in (csv_path, summary_path):
        if output.resolve() in (args.report.resolve(), args.db_path.resolve()):
            raise ValueError('Evaluation output overlaps input.')
    with csv_path.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary_path.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    for row in rows:
        print(f"{row['file']:28} {row['expected_status']:16} {row['actual_status']:16} {'MATCH' if row['status_match'] else 'DIFF'}")
        for field in ('field_mismatches','missing_expected_issue_codes'):
            if row[field]:
                print(f'  {field}: {row[field]}')
    print('\n' + json.dumps(summary, indent=2))
    print(f'\nComparison: {csv_path}\nSummary: {summary_path}')
    if summary['integrity_errors'] or summary['unsafe_payment_documents']:
        return 1
    if (summary['status_matches'] != len(BASELINE) or summary['documents_with_all_checked_fields_correct'] != len(BASELINE)
            or summary['documents_missing_expected_issue_codes']):
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
