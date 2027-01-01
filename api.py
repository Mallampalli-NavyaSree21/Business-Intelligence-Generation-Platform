"""FastAPI backend for the Business Intelligence Generation Platform."""
from __future__ import annotations

import json
import logging
import math
import re
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from agents import LLMClient, LLMError, WorkflowPipeline
from config import Settings, get_settings
from search import BM25Index
from store import Store, ValidationError, utc_now


class RunRequest(BaseModel):
    question: str = Field(min_length=1)
    instructions: str = ""
    force: bool = False
    actor: str = "api"


class ReviewRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    reviewer: str = Field(min_length=1)
    comment: str = ""


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[rank], 2)


def _render_markdown_report(run: dict[str, Any]) -> str:
    findings = run.get("findings") or {}
    lines = [
        f"# BI Report - {run['run_id']}",
        "",
        f"- **Status:** {run['status']}",
        f"- **Created:** {run.get('created_at') or 'unknown'}",
        f"- **Updated:** {run.get('updated_at') or 'unknown'}",
        f"- **Question:** {run['question']}",
    ]
    if run.get("instructions"):
        lines.append(f"- **Instructions:** {run['instructions']}")

    lines.extend(["", "## Summary", "", findings.get("summary", "No summary available.")])
    if findings.get("limitations"):
        lines.extend(["", "### Limitations", ""])
        lines.extend(f"- {item}" for item in findings["limitations"])

    lines.extend(["", "## Findings", ""])
    for item in findings.get("findings") or []:
        lines.extend([
            f"- **{item.get('status', 'uncertain').upper()}:** {item.get('claim', '')}",
            f"  - Sources: {', '.join(item.get('source_ids') or []) or 'none'}",
        ])
        if item.get("metric_ids"):
            lines.append(f"  - Metrics: {', '.join(item['metric_ids'])}")
        if item.get("note"):
            lines.append(f"  - Note: {item['note']}")
    if not findings.get("findings"):
        lines.append("No findings recorded.")

    lines.extend(["", "## Computed Metrics (Python)", ""])
    for metric in run.get("metric_results") or []:
        lines.extend([
            f"### {metric.get('metric_id', 'Metric')}",
            "",
            "```json",
            json.dumps(metric.get("result") or {}, indent=2, ensure_ascii=False),
            "```",
            "",
            f"Source rows: {', '.join(metric.get('source_ids') or []) or 'none'}",
            "",
            "```json",
            json.dumps(metric.get("source_rows") or [], indent=2, ensure_ascii=False),
            "```",
            "",
        ])
    if not run.get("metric_results"):
        lines.append("No computed metrics recorded.")

    lines.extend(["", "## Charts", ""])
    for chart in run.get("charts") or []:
        lines.extend([
            f"### {chart.get('title', 'Chart')}",
            "",
            f"Type: {chart.get('chart_type', 'table')}",
            "",
            "| Label | Value |",
            "| --- | ---: |",
        ])
        lines.extend(
            f"| {label} | {value} |"
            for label, value in zip(chart.get("labels") or [], chart.get("values") or [])
        )
        lines.append("")
    if not run.get("charts"):
        lines.append("No charts recorded.")

    review = run.get("review") or {}
    lines.extend(["", "## Reviewer", ""])
    lines.append(f"- **Verdict:** {review.get('overall_status', 'not recorded')}")
    if review.get("recommendation"):
        lines.append(f"- **Recommendation:** {review['recommendation']}")
    if review.get("flags"):
        lines.extend(["", "### Flags", ""])
        lines.extend(
            f"- **{flag.get('severity', 'warning').upper()}** — claim #{flag.get('claim_index')}: "
            f"{flag.get('reason', '')} (sources: {', '.join(flag.get('source_ids') or []) or 'none'})"
            for flag in review["flags"]
        )
    if review.get("conflicts"):
        lines.extend(["", "### Conflicts", ""])
        lines.extend(f"- {conflict}" for conflict in review["conflicts"])

    lines.extend(["", "## Evidence", ""])
    for item in run.get("evidence") or []:
        lines.extend([
            f"### {item.get('source_id', 'Source')} — {item.get('title', '')}",
            "",
            f"Type: {item.get('source_type', 'unknown')} | Document: {item.get('doc_id', 'unknown')}",
            "",
            "```text",
            item.get("content", ""),
            "```",
            "",
        ])
    if not run.get("evidence"):
        lines.append("No evidence recorded.")

    approvals = run.get("approvals") or []
    lines.extend(["", "## Human Approval", ""])
    if approvals:
        approval = approvals[0]
        lines.extend([
            f"- **Decision:** {approval.get('decision', 'unknown')}",
            f"- **Reviewer:** {approval.get('reviewer', 'unknown')}",
            f"- **Decided at:** {approval.get('decided_at', 'unknown')}",
        ])
        if approval.get("comment"):
            lines.append(f"- **Comment:** {approval['comment']}")
    else:
        lines.append("No human approval record found.")
    return "\n".join(lines).rstrip() + "\n"


def create_app(
    settings: Settings | None = None,
    store: Store | None = None,
    pipeline: WorkflowPipeline | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not hasattr(app.state, "store"):
            db = store or (pipeline.store if pipeline else Store(cfg))
            recovered = db.recover_interrupted_runs(actor="api_startup")
            if recovered:
                logging.getLogger("bi_platform.api").warning(
                    "Recovered %d interrupted run(s): %s", len(recovered), recovered
                )
            app.state.store = db
            app.state.pipeline = pipeline or WorkflowPipeline(store=db, llm=LLMClient(cfg), settings=cfg)
        yield

    app = FastAPI(
        title="Business Intelligence Generation Platform",
        version="0.3.0",
        description="BI data ingestion and reporting API with traceability and human review.",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    if store is not None or pipeline is not None:
        if store is not None:
            db = store
        else:
            assert pipeline is not None
            db = pipeline.store
        recovered = db.recover_interrupted_runs(actor="api_startup")
        if recovered:
            logging.getLogger("bi_platform.api").warning(
                "Recovered %d interrupted run(s): %s", len(recovered), recovered
            )
        app.state.store = db
        app.state.pipeline = pipeline or WorkflowPipeline(store=db, llm=LLMClient(cfg), settings=cfg)

    @app.exception_handler(ValidationError)
    async def _validation_handler(_req: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"error": "validation_error", "detail": str(exc)})

    @app.exception_handler(LLMError)
    async def _llm_handler(_req: Request, exc: LLMError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"error": "llm_error", "detail": str(exc)})

    @app.get("/health")
    def health() -> dict[str, Any]:
        s: Store = app.state.store
        c: Settings = app.state.settings
        db_ok = True
        stats: dict[str, int] = {}
        try:
            stats = s.stats()
        except Exception:
            db_ok = False
        return {
            "status": "ok" if db_ok else "degraded",
            "db_ok": db_ok,
            "llm_configured": bool(c.llm_base_url and c.llm_api_key and c.llm_model),
            "stats": stats,
            "timestamp": utc_now(),
        }

    @app.get("/metrics")
    def metrics() -> dict[str, Any]:
        s: Store = app.state.store
        stats = s.stats()
        runs = s.list_runs(limit=1000)
        by_status: dict[str, int] = {}
        durations: list[float] = []
        attempts: list[int] = []
        for r in runs:
            st = r["status"]
            by_status[st] = by_status.get(st, 0) + 1
            if r.get("duration_ms") is not None:
                durations.append(float(r["duration_ms"]))
            if r.get("attempt_count") is not None:
                attempts.append(int(r["attempt_count"]))

        total_runs = len(runs)
        completed_runs = sum(by_status.get(st, 0) for st in ("awaiting_approval", "approved", "rejected", "completed"))
        failed_runs = by_status.get("failed", 0)

        return {
            "documents_total": stats["documents"],
            "chunks_total": stats["chunks"],
            "records_total": stats["records"],
            "audit_logs_total": stats["audit_logs"],
            "runs_total": total_runs,
            "runs_by_status": by_status,
            "success_rate": round(completed_runs / total_runs, 4) if total_runs else 0.0,
            "failure_rate": round(failed_runs / total_runs, 4) if total_runs else 0.0,
            "avg_duration_ms": round(sum(durations) / len(durations), 2) if durations else 0.0,
            "p95_duration_ms": _percentile(durations, 95),
            "avg_attempts": round(sum(attempts) / len(attempts), 2) if attempts else 0.0,
        }

    @app.get("/documents")
    def list_documents() -> dict[str, Any]:
        return {"documents": app.state.store.list_documents()}

    @app.get("/records")
    def list_records(service: str | None = Query(default=None)) -> dict[str, Any]:
        return {"records": app.state.store.list_records(service=service)}

    @app.post("/seed")
    def seed_sample_data() -> dict[str, Any]:
        return app.state.store.ingest_sample_data(actor="api_seed")

    @app.post("/upload")
    async def upload_file(file: UploadFile = File(...), actor: str = Query(default="ui")) -> dict[str, Any]:
        data = await file.read()
        filename = file.filename or "upload.txt"
        return app.state.store.ingest_document(filename, data, actor=actor)

    @app.get("/search")
    def search(q: str = Query(min_length=1), top_k: int = Query(default=6, ge=1, le=20)) -> dict[str, Any]:
        idx = BM25Index()
        indexed = idx.build_from_store(app.state.store)
        hits = [h.to_dict() for h in idx.search(q, top_k=top_k)]
        return {"query": q, "indexed_entries": indexed, "hits": hits}

    @app.post("/runs")
    def create_run(body: RunRequest) -> dict[str, Any]:
        return app.state.pipeline.run(
            question=body.question,
            instructions=body.instructions,
            force=body.force,
            actor=body.actor,
        )

    @app.get("/runs")
    def list_runs(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        rows = app.state.store.list_runs(limit=limit)
        summaries = [
            {
                "run_id": r["run_id"],
                "question": r["question"],
                "status": r["status"],
                "attempt_count": r.get("attempt_count", 0),
                "duration_ms": r.get("duration_ms"),
                "error_message": r.get("error_message"),
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
            }
            for r in rows
        ]
        return {"runs": summaries}

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        s: Store = app.state.store
        row = s.get_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        hydrated = WorkflowPipeline._hydrate_run(row)
        decisions = [
            {
                "agent_name": d["agent_name"],
                "decision": d["decision"],
                "details": json.loads(d["details_json"]),
                "created_at": d["created_at"],
            }
            for d in s.get_agent_decisions(run_id)
        ]
        return {
            **hydrated,
            "agent_decisions": decisions,
            "approvals": s.get_approvals(run_id),
            "audit_logs": s.get_audit_logs(limit=50, run_id=run_id),
        }

    @app.get("/runs/{run_id}/export")
    def export_run(run_id: str) -> Response:
        s: Store = app.state.store
        row = s.get_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        if row["status"] != "approved":
            raise HTTPException(
                status_code=409,
                detail=f"Run '{run_id}' must be approved before it can be exported",
            )
        run = WorkflowPipeline._hydrate_run(row)
        run["approvals"] = s.get_approvals(run_id)
        safe_run_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)
        return Response(
            content=_render_markdown_report(run),
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="bi-report-{safe_run_id}.md"'},
        )

    @app.post("/runs/{run_id}/resume")
    def resume_run(run_id: str) -> dict[str, Any]:
        try:
            return app.state.pipeline.resume(run_id, actor="api")
        except ValidationError as exc:
            if not app.state.store.get_run(run_id):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise

    @app.post("/runs/{run_id}/review")
    def review_run(run_id: str, body: ReviewRequest) -> dict[str, Any]:
        return app.state.store.record_approval(
            run_id=run_id,
            decision=body.decision,
            reviewer=body.reviewer,
            comment=body.comment,
        )

    @app.get("/audit")
    def audit_logs(run_id: str | None = Query(default=None), limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"audit_logs": app.state.store.get_audit_logs(limit=limit, run_id=run_id)}

    return app


app = create_app()
