import logging
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from agents.approval_agent import approval_node
from agents.ingestion_agent import ingestion_node
from agents.payment_agent import payment_node
from agents.validation_agent import validation_node
from core.audit import append_stage_event
from core.config import DATABASE_PATH
from core.llm import LLMClient
from core.schemas import PaymentResult
from core.state import InvoiceState
from tools.payment_tools import record_payment_event

logger = logging.getLogger(__name__)

Node = Callable[[InvoiceState], InvoiceState]
TERMINAL_STATUSES = {'PAID', 'REJECTED', 'REVIEW_REQUIRED', 'DUPLICATE', 'FAILED'}


def timed_node(stage: str, action: Node, required_key: str) -> Node:
    def execute(state: InvoiceState) -> InvoiceState:
        start = perf_counter()
        error_type = None
        try:
            updates = action(state)
            if required_key not in updates or updates[required_key] is None:
                raise ValueError(f'{stage} did not return {required_key}.')
            if stage == 'payment' and updates.get('status') not in TERMINAL_STATUSES:
                raise ValueError('Payment did not return a terminal status.')
        except Exception as exc:
            # No automatic retry of a payment operation.
            logger.exception('Workflow stage failed: %s', stage)
            updates = {'status': 'FAILED'}
            error_type = type(exc).__name__
        return append_stage_event(
            state, updates, stage, (perf_counter() - start) * 1000, error_type
        )
    return execute


def after_ingestion(state: InvoiceState) -> str:
    extraction = state.get('extraction')
    if (state.get('status') != 'PROCESSING' or extraction is None
            or extraction.invoice is None):
        return 'failure'
    return 'validation'


def after_validation(state: InvoiceState) -> str:
    validation = state.get('validation')
    if (state.get('status') != 'PROCESSING' or validation is None
            or not validation.completed):
        return 'failure'
    # Business errors still require a formal approval/rejection decision.
    return 'approval'


def after_approval(state: InvoiceState) -> str:
    approval = state.get('approval')
    reflection = state.get('reflection')
    if (state.get('status') == 'FAILED' or approval is None or reflection is None):
        return 'failure'
    expected = {
        'APPROVED': 'PROCESSING',
        'REJECTED': 'REJECTED',
        'REVIEW_REQUIRED': 'REVIEW_REQUIRED',
    }[approval.decision]
    if state.get('status') != expected:
        return 'failure'
    # The payment agent logs rejected/held invoices without paying them.
    return 'payment'


def after_payment(state: InvoiceState) -> str:
    # A handled FAILED PaymentResult is already recorded by payment_node.
    return 'done' if state.get('payment') is not None else 'failure'


def build_workflow(llm: LLMClient | None = None,
                   db_path: str | Path = DATABASE_PATH):
    path = Path(db_path)
    client = llm

    def get_client():
        nonlocal client
        if client is None:
            client = LLMClient()
        return client

    def ingestion(state: InvoiceState) -> InvoiceState:
        return ingestion_node(state, llm=get_client())

    def validation(state: InvoiceState) -> InvoiceState:
        return validation_node(state, llm=get_client(), db_path=path)

    def approval(state: InvoiceState) -> InvoiceState:
        return approval_node(state, llm=get_client())

    def payment(state: InvoiceState) -> InvoiceState:
        return payment_node(state, db_path=path)

    def failure(state: InvoiceState) -> InvoiceState:
        start = perf_counter()
        last_event = (state.get('audit_logs') or [{}])[-1]
        stage = last_event.get('stage', 'workflow')
        reason = f'Technical failure in {stage}; mock payment not authorized.'
        if stage == 'payment':
            reason = 'Payment stage failed unexpectedly; reconcile ledger before retrying.'
        result = PaymentResult(
            status='FAILED' if stage == 'payment' else 'SKIPPED', reason=reason
        )
        extraction = state.get('extraction')
        invoice = extraction.invoice if extraction is not None else None
        try:
            persisted = record_payment_event(
                result, invoice, state.get('document_sha256'), state.get('run_id'), path
            )
        except Exception:
            logger.exception('Failure audit persistence failed.')
            persisted = False
        if not persisted:
            logger.error('Failure event could not be persisted to SQLite.')
        return append_stage_event(
            state, {'payment': result, 'status': 'FAILED'}, 'failure',
            (perf_counter() - start) * 1000,
            None if persisted else 'AuditPersistenceError'
        )

    graph = StateGraph(InvoiceState)
    graph.add_node('ingestion', timed_node('ingestion', ingestion, 'extraction'))
    graph.add_node('validation', timed_node('validation', validation, 'validation'))
    graph.add_node('approval', timed_node('approval', approval, 'approval'))
    graph.add_node('payment', timed_node('payment', payment, 'payment'))
    graph.add_node('failure', failure)
    graph.add_edge(START, 'ingestion')
    graph.add_conditional_edges('ingestion', after_ingestion,
                                {'validation': 'validation', 'failure': 'failure'})
    graph.add_conditional_edges('validation', after_validation,
                                {'approval': 'approval', 'failure': 'failure'})
    graph.add_conditional_edges('approval', after_approval,
                                {'payment': 'payment', 'failure': 'failure'})
    graph.add_conditional_edges('payment', after_payment,
                                {'done': END, 'failure': 'failure'})
    graph.add_edge('failure', END)
    return graph.compile()


def run_invoice(invoice_path: str | Path, *, llm: LLMClient | None = None,
                db_path: str | Path = DATABASE_PATH) -> InvoiceState:
    graph = build_workflow(llm=llm, db_path=db_path)
    initial: InvoiceState = {
        'run_id': uuid4().hex,
        'invoice_path': str(invoice_path),
        'status': 'PENDING',
        'reflection_attempts': 0,
        'audit_logs': [],
    }
    return graph.invoke(initial, config={'recursion_limit': 12})