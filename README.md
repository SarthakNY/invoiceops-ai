# InvoiceOps AI

Local multi-agent invoice processing prototype for the Galatiq engineering case study.

InvoiceOps turns heterogeneous invoice documents into structured, validated, policy-controlled mock payment decisions. It uses LangGraph for orchestration, an OpenAI-compatible LLM client for extraction and reasoning, and SQLite for inventory and transaction records. A CLI and Streamlit dashboard share the same backend. No real money is transferred.

## Final evaluation results

The final local evaluation with Qwen2.5:7b via Ollama processed all 20 supplied invoice documents and matched every expected business outcome, with no detected unsafe payments or ledger integrity errors.

| Metric | Initial evaluation | Final evaluation |
|---|---:|---:|
| Documents processed | 20/20 | 20/20 |
| Correct workflow outcomes | 17/20 (85%) | 20/20 (100%) |
| Accuracy across six extraction categories | 98.33% | 100% |
| Due date accuracy | 95% | 100% |
| Line-item accuracy | 95% | 100% |
| Successful mock transactions | 5 | 7 |
| Total mock payments (USD) | $19,140 | $36,300 |
| Documents missing expected issue codes | 2 | 0 |
| Detected unsafe payment documents | 0 | 0 |
| Ledger integrity errors | 0 | 0 |
| Mean stage duration per document | 14.283 s | 14.341 s |

### Final outcome distribution

| Outcome | Expected | Actual |
|---|---:|---:|
| Paid | 7 | 7 |
| Rejected | 9 | 9 |
| Review required | 2 | 2 |
| Duplicate | 2 | 2 |
| Failed | 0 | 0 |
| Total | 20 | 20 |

Targeted, source-grounded normalization of dates, tax percentages and product annotations improved workflow accuracy by 15 percentage points without relaxing financial or payment-authorization safeguards. The final run recorded 20 payment audit events and a median stage duration of 13.519 seconds per document.

Evaluation evidence: [final summary (JSON)](docs/evaluation_summary.json) · [document-by-document comparison (CSV)](docs/evaluation_comparison.csv) · [evaluation methodology and reproduction instructions](docs/EVALUATION.md).

These are measured results from the supplied development dataset, not an independent held-out benchmark or a guarantee of production accuracy. All transactions are simulated; the mock payment total is not measured business savings. Stage timings exclude some setup and presentation overhead and depend on hardware and model behavior.

## Business problem

The supplied Acme Corp scenario describes $2M in annual manual processing losses, a 30% error rate and five-day processing delays. The prototype targets those pain points through automated extraction, deterministic reconciliation, exception routing and an auditable payment ledger. Those numbers describe the case study, not measured savings from this prototype. See [the original brief](CASE_STUDY.md).

## Architecture

```mermaid
flowchart TD
    CLI[CLI] --> I[Ingestion]
    UI[Streamlit] --> I
    I -->|Structured invoice| V[Validation]
    V -->|Completed checks| A[Approval and bounded reflection]
    A -->|Approved, rejected or held| P[Payment agent]
    I -->|Technical failure| F[Failure audit]
    V -->|Technical failure| F
    A -->|Technical failure| F
    P -->|Unexpected failure| F
    P --> L[(SQLite mock ledger)]
    F --> L
    V --> T[Inventory lookup tool]
    T --> D[(SQLite inventory)]
    I -.-> M[LLM: Ollama or Grok]
    V -.-> M
    A -.-> M
    P --> R[JSON report and JSONL audit]
    F --> R
```

| Stage | Responsibility |
|---|---|
| Ingestion | Read PDF, TXT, JSON, CSV and XML; use structured extraction, bounded retries, source-grounded normalization and explicit missing-field issues. |
| Validation | Call inventory tools; aggregate repeated products; check required fields, stock, amounts, taxes, totals and suspicious payment instructions. Deterministic checks govern business decisions. |
| Approval | Compare model proposals and critique against policy; reject errors and hold valid high-value invoices above $10,000 or unsupported currencies for review. Unconfirmed approvals fail closed. |
| Payment | Recheck authorization and validation, write mock transactions atomically, prevent duplicate payments using document identity and financial fingerprints, and hold revisions for reconciliation. |

Read [design decisions and limitations](docs/DESIGN.md) for additional details.

## Quick start

Prerequisites: Python 3.13 (development environment), Ollama installed locally, and the `qwen2.5:7b` model. Internet access is needed for initial dependency and model downloads; invoice processing with Ollama runs locally afterward. No API key is required for the default provider.

Windows PowerShell, from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
ollama pull qwen2.5:7b
ollama list
```

If Ollama is not already running, start `ollama serve` in a separate terminal. If `requirements-lock.txt` is included, use `python -m pip install -r requirements-lock.txt` instead of the unpinned requirements for the captured development environment (Python 3.13 on Windows).

On macOS/Linux, use `python3 -m venv .venv`, `source .venv/bin/activate`, and `cp .env.example .env`. Other commands are the same; platform compatibility has not been independently verified.

The CLI and dashboard initialize their selected database automatically. To initialize the default CLI database explicitly:

```bash
python -m database.setup_db
```

Initial inventory: WidgetA 15, WidgetB 10, GadgetX 5, FakeItem 0. Existing stock is preserved on initialization.

### Model configuration

The default local provider uses `LLM_PROVIDER=ollama`, `OLLAMA_BASE_URL=http://localhost:11434/v1` and `OLLAMA_MODEL=qwen2.5:7b`.

For optional xAI integration, configure `LLM_PROVIDER=grok`, `XAI_API_KEY`, `XAI_BASE_URL=https://api.x.ai/v1` and `XAI_MODEL` in `.env`. This mode requires network access and a supported model available to your xAI account. The local evaluation used Ollama; live Grok behavior has not been verified. Never commit `.env` or an API key.

## Run the CLI

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt
python main.py --invoice_path=data/invoices/invoice_1002.txt --verbose
python main.py --invoice_path=data/invoices/invoice_1001.txt --json
python main.py --help
```

On a fresh ledger, INV-1001 is expected to produce a $5,000 simulated payment. INV-1002 should be rejected because GadgetX stock is insufficient. A repeated INV-1001 should return `DUPLICATE` with its original transaction identifier and no new payment. Model extraction and reflection may vary between runs.

The default database is `inventory.db`; the structured audit file is `logs/processing.jsonl`. Both are local runtime artifacts. Use `--db-path` and `--log-file` to isolate runs. JSON reports go to stdout; diagnostic logs go to stderr.

| Exit code | Meaning |
|---|---|
| 0 | All processed invoices are paid or duplicates. |
| 1 | Technical failure or incomplete processing. |
| 2 | Business rejection/review or invalid CLI arguments. |

## Run the dashboard

```bash
python -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.maxUploadSize 10
```

Open http://127.0.0.1:8501. Select assignment samples or upload supported files, confirm mock processing, and inspect execution, extraction, validation, approval and payment details. Download a JSON report or view payment history. The default isolated dashboard ledger is `logs/dashboard_demo/inventory.db`; shared mode explicitly uses the CLI ledger. This application is intended for local use, not public deployment.

## Evaluation and tests

```bash
python -m pytest tests/ -q
```

The 20 supplied documents include 16 distinct invoice identifiers, cross-format duplicates, a revision, missing data, unknown products, repeated items, malformed dates, tax percentages and incorrect totals. The six extraction categories are invoice ID, vendor, due date, amount, currency and line items.

The baseline evaluation exposed false rejections caused by product annotations and percentage normalization, as well as incomplete date and financial checks. Conservative source-based corrections and dedicated regression tests addressed these failures. The final live run matched all 20 expected outcomes and all checked extraction categories. The tests also cover the approval threshold, reflection limits, tool calls, transaction failures and duplicate prevention.

Use a fresh SQLite ledger for each baseline or repeat full-dataset evaluation. Reusing a previously paid ledger changes the expected duplicate outcomes. See [evaluation methodology and reproduction steps](docs/EVALUATION.md) and the [final results](#final-evaluation-results).

## Repository layout

```text
agents/                Four agent implementations
core/                  Configuration, schemas, model client, graph, reporting and audit
database/              SQLite initialization
data/invoices/         Original case-study fixtures
tools/                 Document, inventory and mock-payment tools
tests/                 Automated regression tests
main.py                CLI entry point
app.py                 Streamlit entry point
evaluate_dataset.py    Read-only report and ledger evaluation
CASE_STUDY.md          Original assignment brief
docs/                  Design and evaluation documentation
```

## Scope and limitations

This is a local prototype, not an accounts-payable production platform. Inventory is a static validation snapshot, not a stock reservation system. Review holds do not implement a human approval UI. Payments are simulated, no vendor bank details are authenticated, and no real bank API is connected. Extraction can still make errors; source-grounded corrections and fail-closed validation reduce risk but cannot establish complete correctness. The provided PDFs are text-extractable; scanned PDFs requiring OCR are outside the demonstrated scope. See [design notes](docs/DESIGN.md) for production extensions.
