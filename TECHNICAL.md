# Technical Notes

## Phase 1 architecture

```text
CSV/doc upload -> validation -> SQLite records and document chunks
                                  |
                     BM25 search + Python metric tools
```

- `store.py` owns SQLite schema, upload validation, stable document chunking,
  deduplication, run state and audit persistence.
- `search.py` indexes document chunks and BI records with pure-Python BM25.
- `metric_tools.py` performs deterministic decimal sums, averages, grouped
  totals and gross-margin calculations. LLM output is not used to calculate
  these values.
- `agents.py` orchestrates Planner, Retriever, Python metric function calls,
  Analyst and Reviewer. Metric tool calls contain only a metric name,
  dimensions and filters; values are calculated in Python from persisted rows.
- Reviewer checks source IDs, computed metric IDs and numeric literals.
  Mismatched or untraceable numbers are downgraded to uncertain and flagged.
- Intermediate plan, retrieved evidence, computed metrics, findings, review
  and agent decisions are saved to SQLite. Failed/interrupted runs resume from
  the last persisted stage; duplicate requests return completed runs or resume
  the existing failed/interrupted run.
- `config.py` loads settings and `workflow_rules.json`; secret values belong
  in `.env`, which is excluded from version control.
- `api.py` exposes ingestion, search, health, metrics, run history, review,
  audit and approved-report export endpoints. Reports are downloadable as
  Markdown only after a human approval is persisted. The production database
  is initialized when the API starts; API tests inject a Store configured
  with a temporary database.
- `app.py` is the Streamlit client. It displays run status, charts, evidence,
  source rows and reviewer flags, provides approval/rejection controls and
  downloads approved reports. API and export failures are shown in the UI.

## CSV validation

Required columns are `record_id`, `region`, `product`, `channel`, `period`,
`revenue`, `units`, `cost`, `owner`, and `updated_at`.

- Periods use `YYYY-MM`; update dates use `YYYY-MM-DD`.
- Revenue, units and cost must be finite non-negative numbers.
- Required fields must be present and non-blank.
- Invalid rows are reported while other valid rows are ingested.
- Duplicate record IDs and identical rows are skipped.
- Uploads are limited to configured extensions and maximum size.

## Metric rules

- Sum and average use decimal arithmetic; reported values are rounded to two
  decimal places using `ROUND_HALF_UP`.
- Group totals sort by group label for deterministic output.
- Gross margin is `(total revenue - total cost) / total revenue * 100`.
- Empty averages, invalid numbers, missing groups and zero-revenue margins
  raise `MetricValidationError`; callers must report them as actionable
  exceptions rather than fabricate a value.

## Persistence and traceability

The store persists documents, chunks, structured rows, runs, intermediate
decisions, approvals and audit entries in SQLite. Document content and CSV
rows are deduplicated. Test helpers in `tests/` configure each Store with a
database under pytest's temporary directory.

## Phase 2 workflow rules

- Planner sets `needs_csv` to request structured BI calculations.
- The model can request up to 8 `calculate_bi_metric` calls. Supported
  calculations and dimensions are listed in `workflow_rules.json`; unexpected
  filters, unsupported metrics and empty selections fail with actionable
  errors.
- Metric results include a stable metric ID, calculated result, source IDs and
  the exact source rows used. Charts contain Python-built labels and values
  referenced by the Analyst's chart request.
- Metric claims must cite their metric ID. Reviewer verifies each number
  against the referenced Python result; summary/insight numbers must match a
  computed result or trigger a warning.
- Human approval/rejection remains explicit and is persisted with reviewer,
  comment and timestamp.

## Phase 3 API and UI

- `api.py` creates the FastAPI application, initializes the SQLite store,
  recovers runs left in `running` state, and wires the workflow pipeline.
- Upload, seed, record/document listing, BM25 search, run creation and history,
  status/details, resume, review, export, audit, health, and operational
  metrics are exposed as JSON or Markdown-download endpoints.
- Validation errors return HTTP 400 and LLM errors return HTTP 502. Missing
  runs return 404; an export request for a run not approved by a human returns
  HTTP 409.
- `/health` reports database status, whether the LLM is configured, and store
  counts. `/metrics` summarizes status counts, success/failure rates, average
  and p95 duration, and attempts across up to the 1,000 most recent runs.
- `app.py` is the Streamlit UI. It consumes the API, supports uploads and
  sample-data loading, shows evidence, computed metrics, source rows, charts,
  findings, reviewer flags, run history, and audit information, and offers
  approval/rejection and approved-report downloads.
- API/UI failures are displayed rather than converted to success-shaped
  responses. The UI's API address defaults to `http://127.0.0.1:8000` and can
  be overridden with `API_BASE_URL`.

## Reliability and observable behavior

- The LLM client uses bounded exponential backoff for transient failures and
  honors a server-provided `Retry-After` delay for rate limits when available.
  Exhausted failures are surfaced and recorded on the run.
- A duplicate request hash includes the normalized question, instructions,
  and current corpus signature. Existing matching runs are returned or
  resumed rather than needlessly creating another run; `force` explicitly
  bypasses this behavior.
- Startup marks stale active runs interrupted. Resume is allowed only for
  failed/interrupted runs and only while the original source corpus signature
  still matches.
- Audit entries record events such as run start, duplicate detection, resume,
  completion, and human review. Persisted agent decisions provide a stage-level
  record of planning, retrieval, metric calculation, analysis, and review.
- Core service configuration is loaded from environment variables and
  `workflow_rules.json`. Secret values belong in local `.env`; it is ignored
  by version control and must never be included in logs or documentation.

## Evaluation and known limitations

Round 5 is the latest complete configured-LLM evaluation: all 20 core cases
completed; 19/20 answers passed; traceability was 19/19; and reviewer verdict
accuracy was 15/19 (78.9%). The four held-out cases completed, with 2/4 answer
outcomes passing and 2/4 verdicts correct. The Round 6 attempt was partial
after repeated HTTP 429 responses. A final month/year period-list parser fix
passes the local suite but has not received a full configured-LLM rerun.

The estimated 83.4% time reduction is calculated against an explicitly
assumed baseline, not measured human task times. Full measurements and
per-case evidence are in [EVALUATION.md](./EVALUATION.md).

## Project lineage

Project 074 is built on Project 072's common core. Its ingestion, persistence,
retrieval, and workflow foundations have been reused for the BI-specific
dataset, deterministic metric tools, reviewer checks, API/UI, and evaluation.
