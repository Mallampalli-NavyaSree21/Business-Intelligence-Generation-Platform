PROJECT 074: Business Intelligence Generation Platform

Users: operations teams, analysts, process owners, tech admins.

Problem: collecting data, deciding and coordinating steps to produce
business intelligence is manual, slow, inconsistent and untraceable.

Stack: Python, FastAPI, Streamlit, SQLite, pure-Python search,
OpenAI-compatible LLM.

Flow: upload CSV/docs + user instructions + workflow rules > validate
> Planner > metric tools (tool calling, computed in Python, never by
LLM) > Analyst (insights, charts, source rows) > Reviewer (numbers
match computed values, flag uncertainty) > human approve/reject >
export report.

Requirements:
- Validated structured output with documented rules.
- Saved state, intermediate decisions and run history.
- Status, evidence, exceptions and actionable errors.
- Audit logs, /health, /metrics.
- Config and secrets in .env; never commit or print .env.
- Handle bad/incomplete data, model outage with retry/backoff,
  duplicates and interrupted runs; never create duplicate records.
- Unit, integration, e2e, and scale tests.
- 15+ reviewed cases including unanswerable cases.

Targets:
- Workflow completion and correctness 90%+.
- Record false positives, false negatives and invalid outputs.
- Traceability 100% for run, inputs and evidence.
- Measure success/retry rate, processing time and p95 thresholds.
- 25%+ time saving, assumed unless measured.

Deliverables:
app, sample business data, API+UI, test set, README, TECHNICAL.md,
EVALUATION.md, SUBMISSION.md, docs/PROJECT_DOCUMENTATION.md, and
docs/HANDOVER_GUIDE.md.

Rules:
- Reuse existing code and remove unused code.
- Brief replies.
- Real results only; never edit expected answers to pass.
- Config and secrets belong in .env.

Phase 1 scope:
- SPEC.md
- sample business data
- upload and ingestion
- CSV/document validation
- deterministic Python metric tools
- unit, integration and scale-focused tests

Phase 1 done

Phase 2 done

Phase 3 scope:
- API upload, run, status, review, export, history, health and metrics
- Streamlit UI with charts, evidence, source rows, reviewer flags and errors
- Approved reports are available as Markdown downloads

Phase 3 done

Phase 4 scope:
- Unit, integration, e2e, and scale tests
- 20 reviewed evaluation cases, including unanswerable, bad-data, and conflict cases
- Real LLM evaluation with paced requests and preserved round results

Phase 4 done

Phase 5 scope:
- Entry-point README, technical notes, submission summary, project documentation, and handover guide
- Report complete Round 5 results separately from partial, rate-limited Round 6 verification

Phase 5 done

