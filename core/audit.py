import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from core.state import InvoiceState

logger = logging.getLogger(__name__)
_AUDIT_LOCK = Lock()


def append_stage_event(
    state: InvoiceState,
    updates: InvoiceState,
    stage: str,
    duration_ms: float,
    error_type: str | None = None,
) -> InvoiceState:
    combined = {**state, **updates}
    extraction = combined.get('extraction')
    invoice = extraction.invoice if extraction is not None else None
    validation = combined.get('validation')
    approval = combined.get('approval')
    payment = combined.get('payment')
    issues = []
    if stage == 'ingestion' and extraction is not None:
        issues = extraction.issues
    elif stage == 'validation' and validation is not None:
        issues = validation.issues

    event = {
        'event': 'stage_completed',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'run_id': combined.get('run_id'),
        'stage': stage,
        'status': combined.get('status', 'PENDING'),
        'invoice_id': invoice.invoice_id if invoice is not None else None,
        'duration_ms': round(duration_ms, 3),
        'issue_codes': sorted({issue.code for issue in issues}),
    }
    if stage == 'approval' and approval is not None:
        event['decision'] = approval.decision
        event['reason_codes'] = approval.reason_codes
        event['reflection_attempts'] = combined.get('reflection_attempts', 0)
    if stage in {'payment', 'failure'} and payment is not None:
        event['payment_status'] = payment.status
        event['transaction_id'] = payment.transaction_id
    if error_type:
        event['error_type'] = error_type

    logger.info('%s', json.dumps(event, ensure_ascii=True))
    # Sequential graph: replace the list with a new, extended list.
    return {**updates, 'audit_logs': [*state.get('audit_logs', []), event]}


def prepare_audit_file(path: str | Path) -> None:
    """Check that the destination can be opened before processing invoices."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8'):
        pass


def persist_run_audit(state: InvoiceState, path: str | Path) -> None:
    """Append a completed run's stage events and terminal summary as JSONL."""
    # Serialization is performed before writing so invalid events do not
    # produce a partially serialized run. Locking below is process-local.
    events = list(state.get('audit_logs', []))
    payment = state.get('payment')
    extraction = state.get('extraction')
    invoice = extraction.invoice if extraction is not None else None
    events.append({
        'event': 'run_completed',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'run_id': state.get('run_id'),
        'invoice_id': invoice.invoice_id if invoice is not None else None,
        'status': state.get('status', 'FAILED'),
        'payment_status': payment.status if payment is not None else None,
        'transaction_id': payment.transaction_id if payment is not None else None,
        'duration_ms': round(sum(e.get('duration_ms', 0) for e in events), 3),
    })
    payload = ''.join(json.dumps(event, ensure_ascii=True, allow_nan=False) + '\n'
                      for event in events)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _AUDIT_LOCK, path.open('a', encoding='utf-8') as file:
        file.write(payload)
        file.flush()

