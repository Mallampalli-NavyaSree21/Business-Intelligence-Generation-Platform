"""Phase 3 tests: FastAPI endpoints, upload, search, run, review, export, health, metrics."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from agents import LLMClient, PlanOutput, WorkflowPipeline
from api import create_app
from config import Settings
from store import Store, sha256_text


def _mock_llm(settings: Settings, fail_status: int | None = None) -> LLMClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail_status is not None:
            return httpx.Response(fail_status, text="upstream outage")
        body = json.loads(request.content.decode("utf-8"))
        if "tools" in body:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "retrieve_evidence",
                                            "arguments": json.dumps({"query": "partner channel report approval", "top_k": 5}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        sys_prompt = body["messages"][0]["content"]
        if "Planner agent" in sys_prompt:
            content = json.dumps({"goal": "Find partner report approval requirements", "subqueries": ["partner channel report approval"], "needs_csv": False})
        elif "Analyst agent" in sys_prompt:
            content = json.dumps(
                {
                    "summary": "Partner channel reports require partner approval.",
                    "findings": [
                        {
                            "claim": "Partner channel reports require partner approval.",
                            "source_ids": ["BI-POLICY#C001"],
                            "status": "supported",
                            "note": "",
                        }
                    ],
                    "answerable": True,
                    "limitations": [],
                }
            )
        else:
            content = json.dumps(
                {
                    "overall_status": "pass",
                    "verified_count": 1,
                    "flagged_count": 0,
                    "unsupported_count": 0,
                    "flags": [],
                    "recommendation": "Verified.",
                }
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return LLMClient(settings, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None)


def _client(tmp_path: Path, fail_status: int | None = None) -> TestClient:
    cfg = Settings(
        llm_base_url="https://mock.local/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        db_path=tmp_path / "api_test.db",
        max_retries=2,
        retry_backoff=0.0,
    )
    store = Store(cfg)
    pipe = WorkflowPipeline(store=store, llm=_mock_llm(cfg, fail_status=fail_status), settings=cfg)
    return TestClient(create_app(settings=cfg, store=store, pipeline=pipe))


def test_health_seed_upload_search_and_metrics(tmp_path: Path) -> None:
    client = _client(tmp_path)
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"
    assert "test-key" not in h.text

    seed = client.post("/seed")
    assert seed.status_code == 200
    assert seed.json()["csv"]["inserted"] == 20

    # Valid + duplicate upload
    doc_bytes = b"# BI-900: Test Note\n\nDocument ID: BI-900\n\nThe BI export review code is BI-APPROVAL-900."
    u1 = client.post("/upload", files={"file": ("BI-900_test.md", doc_bytes, "text/markdown")})
    assert u1.status_code == 200 and u1.json()["status"] == "ingested"
    u2 = client.post("/upload", files={"file": ("BI-900_test.md", doc_bytes, "text/markdown")})
    assert u2.status_code == 200 and u2.json()["status"] == "duplicate"

    # Invalid file extension
    bad = client.post("/upload", files={"file": ("bad.exe", b"nope", "application/octet-stream")})
    assert bad.status_code == 400

    # Search
    sr = client.get("/search", params={"q": "BI-APPROVAL-900", "top_k": 3})
    assert sr.status_code == 200
    assert sr.json()["hits"][0]["doc_id"] == "BI-900"

    # Documents & records
    assert len(client.get("/documents").json()["documents"]) == 3
    assert len(client.get("/records").json()["records"]) == 20

    # BI analysis run, history, detail, duplicate, human approval
    run_res = client.post("/runs", json={"question": "Which approval is required for partner channel reports?"})
    assert run_res.status_code == 200
    run_id = run_res.json()["run_id"]
    assert run_res.json()["status"] == "awaiting_approval"

    dup_res = client.post("/runs", json={"question": "Which approval is required for partner channel reports?"})
    assert dup_res.status_code == 200
    assert dup_res.json()["duplicate"] is True
    assert dup_res.json()["run_id"] == run_id

    detail = client.get(f"/runs/{run_id}")
    assert detail.status_code == 200
    assert len(detail.json()["agent_decisions"]) == 4
    not_approved = client.get(f"/runs/{run_id}/export")
    assert not_approved.status_code == 409
    assert "must be approved" in not_approved.json()["detail"]

    rev = client.post(f"/runs/{run_id}/review", json={"decision": "approved", "reviewer": "lead", "comment": "Looks good"})
    assert rev.status_code == 200 and rev.json()["decision"] == "approved"
    report = client.get(f"/runs/{run_id}/export")
    assert report.status_code == 200
    assert report.headers["content-type"].startswith("text/markdown")
    assert f'filename="bi-report-{run_id}.md"' in report.headers["content-disposition"]
    assert f"# BI Report - {run_id}" in report.text
    assert "BI-POLICY#C001" in report.text
    assert "Looks good" in report.text

    assert len(client.get("/runs").json()["runs"]) == 1
    assert client.get("/runs/RUN-DOESNOTEXIST").status_code == 404
    assert client.get("/runs/RUN-DOESNOTEXIST/export").status_code == 404

    m = client.get("/metrics").json()
    assert m["runs_total"] == 1
    assert m["success_rate"] == 1.0
    assert m["p95_duration_ms"] >= 0

    audit = client.get("/audit", params={"run_id": run_id}).json()
    assert len(audit["audit_logs"]) >= 3


def test_api_handles_invalid_question_and_llm_outage(tmp_path: Path) -> None:
    client = _client(tmp_path, fail_status=503)
    client.post("/seed")

    bad_q = client.post("/runs", json={"question": "hi"})
    assert bad_q.status_code == 400

    outage = client.post("/runs", json={"question": "What is the partner approval policy?"})
    assert outage.status_code == 502
    assert "503" in outage.json()["detail"]

    m = client.get("/metrics").json()
    assert m["runs_total"] == 1
    assert m["failure_rate"] == 1.0


def test_resume_endpoint_continues_a_persisted_run(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.post("/seed").status_code == 200
    store: Store = client.app.state.store
    question = "Which approval is required for partner channel reports?"
    request_hash = sha256_text(f"{question.lower()}||||{store.corpus_signature()}")
    run_id = "RUN-RESUME001"
    store.create_run(run_id, request_hash, question)
    store.update_run(
        run_id,
        status="interrupted",
        plan_json=PlanOutput(
            goal="Find partner reporting approval",
            subqueries=["partner channel report approval"],
            needs_csv=False,
        ).model_dump_json(),
        metric_results_json="[]",
    )

    response = client.post(f"/runs/{run_id}/resume")

    assert response.status_code == 200
    assert response.json()["run_id"] == run_id
    assert response.json()["status"] == "awaiting_approval"
    decisions = store.get_agent_decisions(run_id)
    assert [item["agent_name"] for item in decisions] == ["planner", "retriever", "analyst", "reviewer"]
