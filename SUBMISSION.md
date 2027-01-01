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

Round 5 is the latest complete configured-LLM evaluation. All 20 reviewed
core cases completed; 19/20 answers passed (95%), traceability was 19/19
(100%), and reviewer verdict accuracy was 15/19 (78.9%). The held-out set
completed 4/4 cases; 2/4 answer outcomes passed and 2/4 verdicts were correct.
Round 6 is a partial verification after persistent HTTP 429 responses, not a
replacement for Round 5. The most recent local test run passed 50 tests, with
two dependency deprecation warnings.

## Limitations and follow-up

- Reviewer verdict accuracy is 15/19 (78.9%); further calibration is needed.
- Held-out answer accuracy is 2/4 (50%).
- The final period-list parser fix has local regression coverage but has not
  been re-run through a complete configured-LLM evaluation.
- The 83.4% time-saving estimate uses an assumed baseline; it is not a
  measured human-versus-platform comparison.
- Round 6 was rate-limited and only 10/20 core cases completed.

See [EVALUATION.md](./EVALUATION.md) for scoring definitions and retained
round data, [TECHNICAL.md](./TECHNICAL.md) for implementation notes, and
[docs/HANDOVER_GUIDE.md](./docs/HANDOVER_GUIDE.md) for local operation.
