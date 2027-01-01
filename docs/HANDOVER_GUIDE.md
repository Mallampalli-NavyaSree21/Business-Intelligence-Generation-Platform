# Handover Guide

This guide covers local setup and operation of Project 074. The platform is
built on Project 072's common core and adapted for BI generation, deterministic
metrics, evidence review, and approval.

## 1. Prerequisites and configuration

1. Open a PowerShell terminal in the project root.
2. Install dependencies and create a local environment file:

   ```powershell
   python -m pip install -r requirements.txt
   Copy-Item .env.example .env
   ```

3. Configure the OpenAI-compatible LLM endpoint, model, and API key in the
   local `.env` before creating analysis runs. Do not print, commit, or share
   `.env` or its values.
4. Optionally set `DB_PATH` to choose the SQLite database location. The
   default is `bi_platform.db` under the project root. Keep local database
   files out of source control.

Relevant settings include `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`,
`DB_PATH`, `WORKFLOW_RULES_PATH`, `MAX_RETRIES`,
`RETRY_BACKOFF_SECONDS`, and `REQUEST_TIMEOUT_SECONDS`. UI-to-API routing
uses `API_BASE_URL` and defaults to `http://127.0.0.1:8000`.

## 2. Start the services

Start the API in the first terminal:

```powershell
uvicorn api:app --host 127.0.0.1 --port 8000
```

Start the UI in a second terminal:

```powershell
streamlit run app.py --server.port 8501
```

Open `http://127.0.0.1:8501`. Confirm the sidebar reports the API as healthy.
The health endpoint is also available at `http://127.0.0.1:8000/health`.

## 3. Load data and run a question

1. In the UI, select **Load Sample Data** to load `data/records.csv` and the
   checked-in policy/reference documents. Repeated sample loading is
   deduplicated.
2. Alternatively, upload `.csv`, `.md`, or `.txt` files from **Upload Data**.
   CSV files must provide the required record columns documented in
   [PROJECT_DOCUMENTATION.md](./PROJECT_DOCUMENTATION.md).
3. Enter a focused business question and optional instructions. For metric
   questions, state the period, measure, and dimensions clearly.
4. Select **Run BI Analysis**. Inspect the persisted plan, evidence, metric
   results and exact source rows, findings, chart values, and reviewer flags.
5. Treat `awaiting_approval` as a pending human decision, not an approval.
   Record an explicit approve/reject decision with reviewer identity and
   optional comment.
6. Download the Markdown report only after approval. Rejected or pending
   reports cannot be exported.

Example API checks in PowerShell:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod -Method Post http://127.0.0.1:8000/seed
Invoke-RestMethod http://127.0.0.1:8000/runs
Invoke-RestMethod http://127.0.0.1:8000/metrics
Invoke-RestMethod http://127.0.0.1:8000/audit
```

For run creation, use the UI or POST JSON to `/runs` with a non-empty
`question`; optional fields are `instructions`, `force`, and `actor`. Full
run details are available from `/runs/{run_id}`. The review endpoint expects
`decision` (`approved` or `rejected`), a non-empty `reviewer`, and an optional
`comment`.

## 4. Operations and recovery

- **Health:** `GET /health` reports database health, LLM configuration
  presence, store counts, and timestamp. It does not verify the LLM provider
  by making a request.
- **Metrics:** `GET /metrics` reports run statuses, success/failure rates,
  average/p95 duration, and attempts for up to 1,000 recent runs.
- **Audit:** `GET /audit` lists events; supply `run_id` to filter them.
- **Duplicate requests:** identical normalized questions/instructions against
  the same corpus can return an existing run. Use the UI's force option only
  when intentionally starting another run.
- **Interrupted runs:** API startup marks stale active runs interrupted.
  Resume a failed/interrupted run from the UI or with
  `POST /runs/{run_id}/resume`. Resume is rejected if the input corpus changed.
- **Data safety:** tests use temporary databases. For manual verification,
  use a separate `DB_PATH` to avoid changing a working local database.
- **Database backup:** stop the API before making a filesystem copy of the
  SQLite database; restart the API after the copy is complete.

## 5. Troubleshooting

| Symptom | Check |
| --- | --- |
| UI reports API unreachable | Confirm the API process is running and `API_BASE_URL` points to it. |
| Health is degraded | Inspect API logs and SQLite path/permissions; health checks store access. |
| LLM configuration is incomplete | Configure the endpoint, model, and key locally without printing secret values. |
| LLM returns HTTP 429 | Provider rate limit was reached. The client retries with backoff and honors `Retry-After` when supplied; wait for provider capacity before retrying. |
| `No source rows match metric filters` | Check period, region, product, channel, and whether the corresponding rows were uploaded. |
| A claim is flagged | Inspect the reviewer reason, cited source IDs, Python metric result, and source rows. Do not override a genuine conflict without evidence. |
| Export returns HTTP 409 | Record an explicit human approval first; only approved runs can be exported. |
| Run cannot resume | Resume is limited to failed/interrupted runs and requires the saved corpus signature to match current data. |

## 6. Tests and evaluation

Run the local suite from the project root:

```powershell
python -m pytest -q
```

The latest recorded suite result is 50 passed with two dependency deprecation
warnings. Tests use temporary databases. Do not treat this suite as a
configured-LLM evaluation.

Round 5 is the latest complete configured-LLM evaluation: verdict accuracy
was 15/19 (78.9%) and held-out answer outcomes passed 2/4. The final
period-list parser fix has not been confirmed by a complete LLM rerun. Round 6
was partial after HTTP 429 responses. The reported 83.4% time reduction uses
an assumed baseline. Keep these limitations visible when presenting results;
see [EVALUATION.md](../EVALUATION.md).

## 7. Handover checklist

- [ ] Local `.env` is configured and excluded from version control.
- [ ] API health is `ok` and the UI can reach the API.
- [ ] Sample or approved source data is loaded and validated.
- [ ] Operators know that Python calculates metrics and source evidence is
      inspectable.
- [ ] Human reviewers understand `awaiting_approval`, approve/reject, and
      approval-only export behavior.
- [ ] Database path, backup procedure, audit endpoint, and recovery steps are
      known to the next operator.
- [ ] Evaluation limitations and the need for a full post-fix LLM rerun are
      handed over.
