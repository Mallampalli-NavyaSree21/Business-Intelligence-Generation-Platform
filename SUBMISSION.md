# Project 074 Submission Summary

## Project

**Business Intelligence Generation Platform**

Project 074 supports operations teams, analysts, process owners, and technical
administrators who need to turn CSV data, business documents, instructions, and
workflow rules into consistent, traceable BI reports. It is built on Project
072's common core, adapted to this BI generation workflow.

## Delivered

- FastAPI backend for upload, ingestion, run management, review, export,
  history, health, metrics, search, and audit.
- Streamlit UI for charts, findings, source rows, evidence, reviewer flags,
  approval/rejection, run history, and report downloads.
- SQLite persistence for source data, run stages, decisions, approvals, and
  audit entries.
- Python metric tools for totals, averages, group totals, period changes, and
  gross margin; the LLM selects tools but does not calculate their values.
- Sample business data, policy/reference documents, reviewed test cases, and
  four separately reported held-out cases.
- Unit, integration, end-to-end, regression, and scale tests.
- Operational and technical documentation in `README.md`, `TECHNICAL.md`,
  `EVALUATION.md`, and `docs/`.

## Results

Round 7 completed all 20 core cases: 20/20 answers passed (100%), traceability
was 19/19 (100%), and reviewer verdict accuracy was 17/19 (89.5%). HO-001 and
HO-003 passed in a separate rerun. HO-004 was not run after repeated HTTP 429
responses. HO-001 through HO-004 are regression cases, not new held-out cases.
The most recent local test run passed 55 tests, with two dependency warnings.

## Limitations and follow-up

- Reviewer verdict accuracy is 17/19 (89.5%); further calibration is needed.
- HO-004 was not run after repeated HTTP 429 responses.
- The time-saving estimate uses an assumed baseline; it is not a
  measured human-versus-platform comparison.

See [EVALUATION.md](./EVALUATION.md) for scoring definitions and retained
round data, [TECHNICAL.md](./TECHNICAL.md) for implementation notes, and
[docs/HANDOVER_GUIDE.md](./docs/HANDOVER_GUIDE.md) for local operation.
