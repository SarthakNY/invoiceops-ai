import json
from pathlib import Path

import streamlit as st

from core.config import INVOICE_DIR, LLM_PROVIDER, OLLAMA_MODEL, XAI_MODEL
from core.dashboard import UploadedInvoice, ledger_paths, ledger_snapshot, process_invoices
from main import discover_invoices


STATUS_LABELS = {
    'PAID': 'Paid', 'REJECTED': 'Rejected', 'REVIEW_REQUIRED': 'Review required',
    'DUPLICATE': 'Duplicate', 'FAILED': 'Failed',
}


def show_rows(rows, empty='No records available.'):
    if rows:
        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.caption(empty)


def show_outcome(status, message):
    display = {'PAID': st.success, 'DUPLICATE': st.info,
               'REJECTED': st.error, 'FAILED': st.error,
               'REVIEW_REQUIRED': st.warning}.get(status, st.info)
    display(f'{STATUS_LABELS.get(status, status)} — {message}')


def show_result(report):
    payment = report.get('payment') or {}
    approval = report.get('approval') or {}
    reflection = report.get('reflection') or {}
    extraction = report.get('extraction') or {}
    invoice = extraction.get('invoice') or {}
    validation = report.get('validation') or {}
    show_outcome(report['status'], payment.get('reason') or approval.get('reason') or 'See audit trail.')
    a, b, c = st.columns(3)
    a.metric('Invoice amount', f"{report.get('amount') or '—'} {report.get('currency') or ''}")
    b.metric('Stage duration', f"{report.get('duration_ms', 0) / 1000:.2f} s")
    c.metric('Reflection attempts', report.get('reflection_attempts', 0))
    st.caption(f"Run ID: {report.get('run_id') or 'Unavailable'}")
    tabs = st.tabs(['Execution', 'Extraction', 'Validation', 'Approval & payment'])
    with tabs[0]:
        audit = report.get('audit_logs') or []
        events = {event['stage']: event for event in audit}
        columns = st.columns(4)
        for column, stage in zip(columns, ['ingestion', 'validation', 'approval', 'payment']):
            event = events.get(stage)
            column.metric(stage.capitalize(), f"{event['duration_ms'] / 1000:.2f} s" if event else 'Not run')
            column.caption(event['status'] if event else 'Skipped by routing')
        show_rows([{'Stage': e['stage'], 'Status': e['status'], 'Seconds': round(e['duration_ms'] / 1000, 3),
                    'Issues': ', '.join(e.get('issue_codes', []))} for e in audit])
        with st.expander('Structured stage events'):
            st.json(audit)
    with tabs[1]:
        if invoice:
            st.write('Vendor:', invoice.get('vendor') or 'Unavailable')
            st.write('Invoice ID:', invoice.get('invoice_id') or 'Unavailable')
            st.write('Invoice date:', invoice.get('invoice_date') or 'Unavailable')
            st.write('Due date:', invoice.get('due_date') or 'Unavailable')
            show_rows(invoice.get('items', []), 'No line items extracted.')
        else:
            st.warning('No invoice was extracted.')
        st.subheader('Normalization corrections')
        show_rows(extraction.get('corrections', []), 'No corrections recorded.')
        with st.expander('Complete extracted data'):
            st.json(extraction)
    with tabs[2]:
        st.write('Validation passed:', report.get('validation_passed'))
        a, b = st.columns(2)
        a.metric('Expected total', validation.get('expected_total') or '—')
        b.metric('Total difference', validation.get('total_difference') or '—')
        st.subheader('Inventory checks')
        show_rows(validation.get('inventory_checks', []))
        st.subheader('Issues and warnings')
        show_rows(validation.get('issues', extraction.get('issues', [])), 'No issues recorded.')
    with tabs[3]:
        st.write('Approval:', approval.get('decision', 'Unavailable'))
        st.write('Reason:', approval.get('reason', 'Unavailable'))
        st.write('Reason codes:', ', '.join(approval.get('reason_codes', [])) or 'None')
        st.write('VP review flag:', approval.get('requires_vp_review'))
        st.write('Reflection consistent:', reflection.get('consistent'))
        st.write('Critique:', reflection.get('feedback') or 'No additional feedback recorded.')
        st.divider()
        st.write('Mock payment status:', payment.get('status', 'Unavailable'))
        st.write('Transaction ID:', payment.get('transaction_id') or 'None')
        st.write('Payment reason:', payment.get('reason') or 'Unavailable')


def show_summary(summary):
    counts = summary['status_counts']
    for column, status in zip(st.columns(5), STATUS_LABELS):
        column.metric(STATUS_LABELS[status], counts[status])
    st.caption(f"Processed {summary['processed']} / {summary['requested']} invoices · "
               f"{summary['duration_ms'] / 1000:.2f} s total measured stage time")
    totals = summary['mock_payments_by_currency']
    st.write('New mock payments in this run:', ', '.join(f'{v} {k}' for k, v in totals.items()) or 'None')
    for error in summary['errors']:
        st.error(error)
    show_rows([{'File': r['invoice_path'], 'Invoice': r.get('invoice_id'), 'Vendor': r.get('vendor'),
                'Amount': r.get('amount'), 'Currency': r.get('currency'), 'Status': r['status'],
                'Seconds': round(r['duration_ms'] / 1000, 2)} for r in summary['results']])
    st.download_button('Download JSON report', json.dumps(summary, indent=2, ensure_ascii=True, allow_nan=False),
                       file_name='invoiceops_report.json', mime='application/json')
    if summary['results']:
        index = st.selectbox('Inspect invoice result', range(len(summary['results'])),
                             format_func=lambda i: f"{i + 1}. {summary['results'][i]['invoice_path']} — {summary['results'][i]['status']}")
        show_result(summary['results'][index])


def show_history(db_path):
    try:
        history = ledger_snapshot(db_path)
    except Exception as exc:
        st.error(f'Unable to read ledger: {type(exc).__name__}. Check database initialization.')
        return
    a, b, c = st.columns(3)
    a.metric('Recorded payments', history['transaction_count'])
    b.metric('Audit events', history['event_count'])
    c.metric('Paid totals', ', '.join(f"{r['amount']} {r['currency']}" for r in history['totals']) or 'None')
    st.caption('Totals cover all recorded transactions in this ledger. Tables show the latest 100 records.')
    st.subheader('Inventory snapshot')
    show_rows(history['inventory'], 'Inventory will appear after the first run initializes this ledger.')
    st.subheader('Mock payment transactions')
    show_rows(history['transactions'])
    st.subheader('Payment audit events')
    show_rows(history['events'])


def main():
    st.set_page_config(page_title='InvoiceOps AI', page_icon='📄', layout='wide')
    st.title('InvoiceOps AI')
    st.caption('Invoice intelligence · validation · policy-controlled mock payments')
    st.sidebar.header('Workspace')
    mode = st.sidebar.radio('Ledger', ['Dashboard demo (isolated)', 'Shared CLI ledger'])
    shared = mode == 'Shared CLI ledger'
    db_path, log_file = ledger_paths(shared)
    st.sidebar.caption(f'Model provider: {LLM_PROVIDER}')
    st.sidebar.caption(f'Model: {XAI_MODEL if LLM_PROVIDER == "grok" else OLLAMA_MODEL}')
    st.sidebar.caption(f'Ledger: {db_path.name} ({"CLI" if shared else "demo"})')
    st.sidebar.info('Local prototype. All payments are simulated. No banking API is connected.')
    if shared:
        st.warning('Shared ledger: these runs affect the same mock payment records used by the CLI.')
    else:
        st.info('Isolated demo ledger. It persists across runs and does not modify the CLI database.')
    processing, history = st.tabs(['Process invoices', 'Payment history'])
    key = 'invoiceops_summary_shared' if shared else 'invoiceops_summary_demo'
    with processing:
        source = st.radio('Invoice source', ['Assignment samples', 'Upload files'], horizontal=True)
        samples, uploads = [], []
        if source == 'Assignment samples':
            try:
                files = discover_invoices(Path(INVOICE_DIR))
            except OSError:
                files = []
                st.error('Sample invoice directory is unavailable.')
            selected = st.multiselect('Select invoices', [p.name for p in files])
            all_samples = st.checkbox('Process all assignment samples')
            samples = files if all_samples else [p for p in files if p.name in selected]
        else:
            files = st.file_uploader('Upload invoices', type=['txt', 'pdf', 'json', 'csv', 'xml'], accept_multiple_files=True)
            uploads = [UploadedInvoice(file.name, file.getvalue()) for file in files]
            st.caption('Limits: 10 MiB per file, 50 MiB combined, maximum 50 files. Extraction limits also apply.')
        count = len(samples) + len(uploads)
        confirmed = st.checkbox('I understand that approved invoices create mock payment records.', key=f'confirm_{shared}')
        if st.button(f'Process {count} invoice(s)', type='primary', disabled=not count or not confirmed):
            progress = st.progress(0)
            status = st.empty()
            def update(done, total, name):
                progress.progress(done / total)
                status.text(f'{done}/{total} completed · {name}')
            with st.spinner('Running invoice workflow...'):
                st.session_state[key] = process_invoices(samples, uploads, db_path=db_path,
                                                          log_file=log_file, on_progress=update)
            status.text('Processing finished. Review the results below.')
        if key in st.session_state:
            st.divider()
            st.subheader('Latest execution in this session')
            show_summary(st.session_state[key])
    with history:
        st.subheader('Persistent ledger')
        st.button('Refresh history')
        show_history(db_path)


if __name__ == '__main__':
    main()
