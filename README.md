# Project 074: Business Intelligence Generation Platform

Project 074 is a traceable workflow for turning business CSVs, documents,
instructions, and workflow rules into reviewed BI reports. It is built on
Project 072's common core, adapted here for deterministic business metrics,
evidence-based analysis, review, and human approval.

## Overview

Operations teams, analysts, process owners, and technical administrators often
collect data and coordinate report production manually. This makes the work
slow, inconsistent, and difficult to audit. The platform validates uploaded
inputs, retrieves relevant evidence, calculates metrics in Python, drafts
findings and charts, checks claims, records review decisions, and exports only
human-approved reports.

The expected outcome is at least 90% workflow completion and answer
correctness, 100% traceability for completed questions, measured reliability
and latency, and 25%+ time saved. The time-saving baseline is an assumption,
not a timed human study.

### Current evaluated outcome

Round 5 is the latest complete configured-LLM evaluation:

- Core set: 20/20 workflows completed; 19/20 answers passed (95%).
- Traceability: 19/19 completed question cases (100%).
- Reviewer verdict accuracy: 15/19 (78.9%), below target.
- Held-out set: 2/4 answer outcomes passed; 2/4 verdicts were correct.
- P95 processing time: 21,416 ms, below the documented 60,000 ms threshold.
- Estimated time reduction: 83.4% against the assumed baseline; not measured.

Round 6 was only a partial verification: 10/20 core cases completed and 10
failed after repeated HTTP 429 responses. A final period-parser fix is covered
by local tests but has not been confirmed by a complete LLM rerun. See
[EVALUATION.md](./EVALUATION.md) for round-by-round results, exact scoring,
and preserved per-case records.

## Run locally

Use the project root as the working directory.

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set the LLM endpoint, model, and key in your local `.env` before running
question workflows. Do not commit or print `.env`. The application defaults
to SQLite at `bi_platform.db`; set `DB_PATH` in the local environment to choose
a different path.

Start the API in one terminal:

```powershell
uvicorn api:app --host 127.0.0.1 --port 8000
```

Start the Streamlit UI in another terminal:

```powershell
streamlit run app.py --server.port 8501
```

Open `http://127.0.0.1:8501`, confirm the API is healthy, then choose **Load
Sample Data** or upload `.csv`, `.md`, or `.txt` files. Enter a BI question,
inspect evidence, metrics, findings, and reviewer flags, then approve or reject
the run. Only approved runs can be exported as Markdown.

## Workflow and data

```text
CSV/documents + question + instructions
  -> validation and persistence
  -> Planner and evidence retrieval
  -> Python metric tools (when needed)
  -> Analyst findings and charts
  -> Reviewer checks, flags, and conflicts
  -> human approval/rejection
  -> approved Markdown report
```

The sample business dataset is in `data/records.csv`; policy and reference
documents are under `data/`. The CSV contract requires:

```text
record_id, region, product, channel, period, revenue, units, cost, owner, updated_at
```

Periods use `YYYY-MM`; dates use `YYYY-MM-DD`. Invalid rows are reported,
while valid rows in the same upload can be ingested. Duplicate record IDs and
identical documents/rows are deduplicated.

Python uses decimal arithmetic and half-up rounding to calculate sums,
averages, group totals, period changes, and gross margin. The LLM may select
metric tools but does not calculate the values. Findings retain source IDs,
metric IDs, and source rows for review.

## API

- `GET /health`, `GET /metrics`
- `POST /seed`, `POST /upload`, `GET /documents`, `GET /records`
- `GET /search?q=...`
- `POST /runs`, `GET /runs`, `GET /runs/{run_id}`
- `POST /runs/{run_id}/review` with `approved` or `rejected`
- `POST /runs/{run_id}/resume`
- `GET /runs/{run_id}/export` (approved runs only)
- `GET /audit`

Validation failures are returned as actionable errors. Model failures are
surfaced as LLM errors; interrupted runs can resume from persisted checkpoints.

## Screenshots

### Computed BI charts

![Example BI answer charts](screenshots/answerchart.png)

### Evidence-backed findings and source rows

![Example findings with supporting sources](screenshots/findings.png)

### Reviewer verdict and human approval controls

![Reviewer verdict and human review controls](screenshots/reviwerverdict.png)

## Tests

Run the complete local suite:

```powershell
python -m pytest -q
```

The latest recorded run passed **50 tests**, with two dependency deprecation
warnings. Coverage includes unit, integration, API/UI workflow, regression,
and scale tests; pytest tests use temporary databases. The scale test checks
ingestion/deduplication and search behavior. The configured-LLM evaluation is
separate and should not be confused with the local test suite.

## Pending and limitations

- Raise reviewer verdict accuracy from 15/19 (78.9%); this is below target.
- Improve held-out answer performance; only 2/4 held-out answers passed.
- Rerun the configured LLM evaluation after the final period-parser fix when
  the endpoint is no longer rate-limited.
- Replace the assumed time-saving baseline with a measured human workflow.
- Round 6 is partial due to HTTP 429 responses and is not a complete result.

See [TECHNICAL.md](./TECHNICAL.md), [SUBMISSION.md](./SUBMISSION.md),
[project documentation](./docs/PROJECT_DOCUMENTATION.md), and the
[handover guide](./docs/HANDOVER_GUIDE.md) for implementation and operations.
