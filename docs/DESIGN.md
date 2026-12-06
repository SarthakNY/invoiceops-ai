# Design decisions

## Orchestration and trust boundaries

LangGraph uses a sequential state graph with explicit conditional routing for technical failures. The four agents share a typed invoice state. Business errors continue through approval and the payment agent to record a rejection or hold; technical failures route to a failure audit. Reflection is bounded inside the approval stage, not an unrestricted autonomous loop.

The LLM is used for extraction, inventory-tool requests, approval proposals and critique. Pydantic validates structured responses and retries are bounded. Database evidence and deterministic financial and approval policy checks are authoritative. Model confidence alone does not authorize payment. The payment agent rechecks the conditions before calling the mock payment tool. Unexpected payment errors must be reconciled against the ledger before retrying.

## Input normalization

Preserve source values where possible and record corrections. Known OCR-like formatting, explicit percentages and unambiguous dates are normalized. Order annotations on known product names are separated from identity only under restricted rules. Unknown variants remain unknown. Repeated line items are retained for financial calculation and aggregated by normalized product for inventory checks. Conflicting or unresolved values are surfaced rather than silently invented. The system does not provide exhaustive field-level evidence binding for every extracted value.

## Transaction safety

SQLite stores inventory, mock transactions and payment events. Atomic transaction handling and identity checks protect the mock ledger from repeated payment. Document hashes detect exact document identity; normalized vendor/invoice identity and financial fingerprints support duplicate recognition across file formats. Revisions and changed financial details require reconciliation rather than issuing another payment. Amounts in the ledger use integer minor units; financial checks use Decimal. Inventory is not decremented by payment because the case describes validation against an inventory snapshot.

The approval threshold is strictly greater than $10,000. Business errors are rejected, while otherwise valid high-value invoices and unsupported currencies are held for review. There is no external VP service or real banking integration. The review outcome is a terminal prototype decision, not a completed human authorization workflow.

## Observability

Each run has an ID, document hash, typed stage results, durations, issues and a terminal outcome. JSONL stores structured events and the CLI emits text or JSON reports. The dashboard exposes those same results and read-only ledger history. Stage status in the raw audit is the workflow status at the time the stage completed; PROCESSING does not indicate an agent is still running. Measured stage durations exclude some setup and presentation overhead.

## Deployment and security limits

The default model runs locally through Ollama. Optional Grok mode calls a remote model and requires explicit credentials and network access. Do not send sensitive real invoices to a remote provider without appropriate approval. The local Streamlit application has no multi-tenant authentication or authorization and is bound to loopback in the documented command. Prompt-injection safeguards, source checks and policy validation are not comprehensive security guarantees. File parsing and upload controls reduce risk but are not a hardened document sandbox.

## Production extensions

An actual deployment would need vendor master-data verification and banking authorization, a human-review queue with role-based access and immutable approvals, durable workflow checkpoints, inventory/reservation semantics coordinated with the ERP, secure document storage and retention, independent audit and reconciliation, and monitoring across diverse held-out invoices. Evaluate extraction accuracy, decision accuracy, unsafe-payment risk, latency and cost separately. The 20 supplied documents are a development evaluation set, not a representative independent benchmark. No measured cost savings or production SLA is claimed.
