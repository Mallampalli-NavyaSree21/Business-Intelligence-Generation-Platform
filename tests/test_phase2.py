"""Phase 2 tests: validation, retry logic, tool-calling retriever, reviewer flagging, persistence."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agents import (
    AnalystOutput,
    EvidenceItem,
    Finding,
    LLMClient,
    LLMError,
    PlanOutput,
    WorkflowPipeline,
    extract_json_object,
    validate_computed_metrics,
    validate_findings_grounding,
)
from config import Settings
from store import Store, ValidationError


def _settings(tmp_path: Path, retries: int = 3) -> Settings:
    return Settings(
        llm_base_url="https://mock.local/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        db_path=tmp_path / "test_phase2.db",
        max_retries=retries,
        retry_backoff=0.0,
    )


def _mock_transport_sequence(responses: list[httpx.Response]) -> httpx.MockTransport:
    state = {"i": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        idx = min(state["i"], len(responses) - 1)
        state["i"] += 1
        return responses[idx]

    return httpx.MockTransport(handler)


def _metric_workflow_llm(settings: Settings, counts: dict[str, int]) -> LLMClient:
    source_ids = [f"REC-{index:03d}" for index in range(13, 21)]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("tools"):
            tool_name = body["tools"][0]["function"]["name"]
            if tool_name == "retrieve_evidence":
                counts["retriever"] = counts.get("retriever", 0) + 1
                tool_calls = [{
                    "id": "retrieve-1",
                    "type": "function",
                    "function": {
                        "name": "retrieve_evidence",
                        "arguments": json.dumps({"query": "March 2026 total revenue", "top_k": 5}),
                    },
                }]
            else:
                counts["metric_tools"] = counts.get("metric_tools", 0) + 1
                tool_calls = [
                    {
                        "id": "metric-1",
                        "type": "function",
                        "function": {
                            "name": "calculate_bi_metric",
                            "arguments": json.dumps({
                                "metric": "sum_revenue",
                                "filters": {"period": "2026-03"},
                            }),
                        },
                    },
                    {
                        "id": "metric-2",
                        "type": "function",
                        "function": {
                            "name": "calculate_bi_metric",
                            "arguments": json.dumps({
                                "metric": "group_revenue",
                                "filters": {"period": "2026-03"},
                                "group_by": "region",
                            }),
                        },
                    },
                ]
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "tool_calls": tool_calls}}]},
            )

        system_prompt = body["messages"][0]["content"]
        if "Planner agent" in system_prompt:
            counts["planner"] = counts.get("planner", 0) + 1
            content = {
                "goal": "Calculate March 2026 revenue",
                "subqueries": ["March 2026 revenue"],
                "needs_csv": True,
            }
        elif "Analyst agent" in system_prompt:
            counts["analyst"] = counts.get("analyst", 0) + 1
            content = {
                "summary": "March revenue totaled 1035000.00.",
                "insights": ["West revenue was 332000.00."],
                "findings": [
                    {
                        "claim": "March revenue totaled 1035000.00.",
                        "source_ids": ["METRIC-001", *source_ids],
                        "metric_ids": ["METRIC-001"],
                        "status": "supported",
                    },
                    {
                        "claim": "West revenue totaled 332000.00.",
                        "source_ids": ["METRIC-002", *source_ids],
                        "metric_ids": ["METRIC-002"],
                        "status": "supported",
                    },
                ],
                "charts": [{
                    "chart_type": "bar",
                    "title": "March revenue by region",
                    "metric_id": "METRIC-002",
                }],
                "answerable": True,
                "limitations": [],
            }
        else:
            counts["reviewer"] = counts.get("reviewer", 0) + 1
            content = {
                "overall_status": "pass",
                "verified_count": 2,
                "flagged_count": 0,
                "unsupported_count": 0,
                "flags": [],
                "conflicts": [],
                "recommendation": "Computed values match the Python metric results.",
            }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})

    return LLMClient(settings, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None)


def test_extract_json_handles_fences() -> None:
    raw = "```json\n{\"goal\": \"Find monthly revenue\", \"subqueries\": [\"monthly revenue\"]}\n```"
    parsed = extract_json_object(raw)
    plan = PlanOutput.model_validate(parsed)
    assert plan.subqueries == ["monthly revenue"]


def test_llm_client_retries_on_503(tmp_path: Path) -> None:
    transport = _mock_transport_sequence(
        [
            httpx.Response(503, json={"error": "temporary outage"}),
            httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"goal": "find monthly revenue", "subqueries": ["monthly revenue"]})}}]},
            ),
        ]
    )
    client = LLMClient(_settings(tmp_path), transport=transport, sleep_fn=lambda _: None)
    plan = client.chat_json("sys", "user", PlanOutput)
    assert plan.goal == "find monthly revenue"
    assert client.call_count == 2
    assert client.retry_count == 1


def test_llm_client_counts_json_mode_fallback_as_a_retry(tmp_path: Path) -> None:
    transport = _mock_transport_sequence(
        [
            httpx.Response(400, json={"error": "response_format is unsupported"}),
            httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"goal": "find revenue", "subqueries": ["revenue"]})}}]},
            ),
        ]
    )
    client = LLMClient(_settings(tmp_path), transport=transport, sleep_fn=lambda _: None)

    plan = client.chat_json("sys", "user", PlanOutput)

    assert plan.goal == "find revenue"
    assert client.call_count == 2
    assert client.retry_count == 1


def test_llm_client_redacts_api_key_on_error(tmp_path: Path) -> None:
    transport = _mock_transport_sequence([httpx.Response(401, text="bad key test-key")])
    client = LLMClient(_settings(tmp_path), transport=transport, sleep_fn=lambda _: None)
    with pytest.raises(LLMError) as exc_info:
        client.chat_completion([{"role": "user", "content": "hi"}])
    assert "test-key" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_reviewer_flags_fake_source_id_and_wrong_number(tmp_path: Path) -> None:
    from agents import EvidenceItem

    evidence = [
        EvidenceItem(
            source_id="BI-POLICY#C001",
            source_type="chunk",
            doc_id="BI-POLICY",
            title="BI Reporting Policy",
            content="Partner channel reports require 1 partner approval.",
            score=4.2,
        )
    ]
    findings = [
        Finding(claim="Partner channel reports require 1 partner approval.", source_ids=["BI-POLICY#C001"], status="supported"),
        Finding(claim="Fake claim citing nonexistent source.", source_ids=["BI-MISSING#C001"], status="supported"),
        Finding(claim="Partner channel reports require 99 partner approvals.", source_ids=["BI-POLICY#C001"], status="supported"),
    ]
    updated, flags = validate_findings_grounding(findings, evidence, min_overlap_ratio=0.25)
    assert updated[0].status == "supported"
    assert updated[1].status == "unsupported"
    assert updated[2].status == "uncertain"
    assert len(flags) == 2


def test_full_pipeline_tool_call_persistence_dedup_and_approval(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()

    def handler(request: httpx.Request) -> httpx.Response:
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
                                            "arguments": json.dumps(
                                                {"query": "partner channel report approval", "top_k": 5}
                                            ),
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
            content = json.dumps(
                {
                    "goal": "Find approval requirements for partner channel reports",
                    "subqueries": ["partner channel report approval"],
                    "needs_csv": False,
                    "rationale": "Check the reporting policy document",
                }
            )
        elif "Analyst agent" in sys_prompt:
            content = json.dumps(
                {
                    "summary": "Partner channel reports require one partner approval.",
                    "findings": [
                        {
                            "claim": "Partner channel reports require one partner approval.",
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
                    "recommendation": "Verified against the BI reporting policy.",
                }
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm = LLMClient(settings, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None)
    pipeline = WorkflowPipeline(store=store, llm=llm, settings=settings)

    result = pipeline.run("How many partner approvals are required for partner channel reports?")
    assert result["duplicate"] is False
    assert result["status"] == "awaiting_approval"
    assert len(result["evidence"]) >= 1
    assert result["review"]["overall_status"] == "pass", result["review"]

    # Persisted decisions for all 4 steps
    decisions = store.get_agent_decisions(result["run_id"])
    assert [d["agent_name"] for d in decisions] == ["planner", "retriever", "analyst", "reviewer"]

    # Duplicate request returns same run_id
    dup = pipeline.run("How many partner approvals are required for partner channel reports?")
    assert dup["duplicate"] is True
    assert dup["run_id"] == result["run_id"]

    # Human approval updates status and audit log
    approval = store.record_approval(result["run_id"], "approved", "analyst1", "Verified.")
    assert approval["decision"] == "approved"
    assert store.get_run(result["run_id"])["status"] == "approved"


def test_metric_tool_calls_use_python_values_and_build_chart(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    counts: dict[str, int] = {}
    pipeline = WorkflowPipeline(
        store=store,
        llm=_metric_workflow_llm(settings, counts),
        settings=settings,
    )

    run = pipeline.run("What was total revenue in March 2026?")

    assert run["status"] == "awaiting_approval"
    assert [item["result"]["value"] for item in run["metric_results"][:1]] == ["1035000.00"]
    assert run["metric_results"][0]["source_ids"] == [f"REC-{i:03d}" for i in range(13, 21)]
    assert run["review"]["overall_status"] == "pass"
    assert run["charts"] == [{
        "chart_type": "bar",
        "title": "March revenue by region",
        "metric_id": "METRIC-002",
        "labels": ["East", "North", "South", "West"],
        "values": ["269000.00", "245000.00", "189000.00", "332000.00"],
    }]
    assert counts == {
        "planner": 1,
        "retriever": 1,
        "metric_tools": 1,
        "analyst": 1,
        "reviewer": 1,
    }
    assert run["attempt_count"] == 5
    assert run["retries"] == 0
    assert pipeline.llm.call_count == 5
    decisions = store.get_agent_decisions(run["run_id"])
    assert [decision["agent_name"] for decision in decisions] == [
        "planner", "retriever", "metric_tools", "analyst", "reviewer",
    ]
    persisted = store.get_run(run["run_id"])
    assert json.loads(persisted["metric_results_json"])[0]["result"]["value"] == "1035000.00"


def test_reviewer_covers_metric_rows_but_flags_document_metric_conflicts(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    counts: dict[str, int] = {}
    pipeline = WorkflowPipeline(
        store=store,
        llm=_metric_workflow_llm(settings, counts),
        settings=settings,
    )
    metric_results = [
        pipeline._calculate_metric({"metric": "group_revenue", "group_by": dimension}, f"METRIC-{index:03d}")
        for index, dimension in enumerate(("region", "product", "channel"), start=1)
    ]
    source_rows = {row["record_id"]: row for result in metric_results for row in result["source_rows"]}
    evidence = [
        EvidenceItem(
            source_id=record_id,
            source_type="record",
            doc_id="records.csv",
            title=f"{source_rows[record_id]['region']} {source_rows[record_id]['product']}",
            content=" ".join(f"{key} {value}" for key, value in source_rows[record_id].items()),
            score=1.0,
        )
        for record_id in ("REC-006", "REC-007", "REC-008")
    ]
    evidence.extend(
        EvidenceItem(
            source_id=result["metric_id"],
            source_type="metric",
            doc_id="computed_metrics",
            title=result["result"]["metric"],
            content=json.dumps(result["result"], sort_keys=True),
            score=0.0,
        )
        for result in metric_results
    )
    claims = [
        ("North revenue totaled 751000.00.", "METRIC-001"),
        ("West revenue totaled 677000.00.", "METRIC-001"),
        ("Analytics Platform revenue totaled 941000.00.", "METRIC-002"),
        ("Process Automation revenue totaled 666000.00.", "METRIC-002"),
        ("Direct channel revenue totaled 1132000.00.", "METRIC-003"),
        ("Partner channel revenue totaled 820000.00.", "METRIC-003"),
    ]
    findings = [
        Finding(
            claim=claim,
            source_ids=[metric_id],
            metric_ids=[metric_id],
            status="supported",
        )
        for claim, metric_id in claims
    ]
    analyst = AnalystOutput(
        summary="The computed breakdowns cover region, product, and channel.",
        findings=findings,
    )
    question = "Which region has the highest revenue, and how does revenue vary by product and channel?"

    reviewed, review = pipeline._review(question, evidence, analyst, metric_results)

    assert all(finding.status == "supported" for finding in reviewed.findings)
    assert review.overall_status == "pass"
    assert review.flags == []
    assert review.conflicts == []

    document = EvidenceItem(
        source_id="BI-REPORT#C001",
        source_type="chunk",
        doc_id="BI-REPORT",
        title="Regional Revenue Summary",
        content="North region revenue totaled 999999.00 for the full business dataset.",
        score=2.0,
    )
    conflicting_analyst = analyst.model_copy(
        update={
            "findings": [
                *findings,
                Finding(
                    claim="The report states North revenue totaled 999999.00.",
                    source_ids=["BI-REPORT#C001", "METRIC-001"],
                    metric_ids=["METRIC-001"],
                    status="supported",
                ),
            ]
        }
    )
    _, conflict_review = pipeline._review(
        question, [*evidence, document], conflicting_analyst, metric_results
    )

    assert conflict_review.overall_status == "needs_review"
    assert any("cross-document conflict" in conflict.lower() for conflict in conflict_review.conflicts)


def test_reviewer_flags_numbers_that_disagree_with_computed_metric(tmp_path: Path) -> None:
    analyst = AnalystOutput(
        summary="March revenue totaled 999.00.",
        findings=[
            Finding(
                claim="March revenue totaled 999.00.",
                source_ids=["METRIC-001"],
                metric_ids=["METRIC-001"],
                status="supported",
            )
        ],
    )
    checked, flags = validate_computed_metrics(
        analyst,
        [{
            "metric_id": "METRIC-001",
            "result": {"metric": "sum_revenue", "value": "1035000.00", "row_count": 8},
        }],
    )
    assert checked.findings[0].status == "uncertain"
    assert any("not supported" in flag.reason for flag in flags)


def test_duplicate_request_resumes_persisted_metric_checkpoint(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    counts: dict[str, int] = {}
    pipeline = WorkflowPipeline(store=store, llm=_metric_workflow_llm(settings, counts), settings=settings)
    analyze = pipeline._analyze
    first = {"value": True}

    def interrupt_once(question: str, instructions: str, evidence: list, metrics: list | None = None) -> AnalystOutput:
        if first["value"]:
            first["value"] = False
            raise RuntimeError("simulated process interruption")
        return analyze(question, instructions, evidence, metrics)

    pipeline._analyze = interrupt_once  # type: ignore[method-assign]
    question = "What was total revenue in March 2026?"
    with pytest.raises(RuntimeError, match="simulated process interruption"):
        pipeline.run(question)

    interrupted = store.list_runs()[0]
    assert interrupted["status"] == "failed"
    assert json.loads(interrupted["metric_results_json"])[0]["result"]["value"] == "1035000.00"

    store.update_run(interrupted["run_id"], status="running")
    assert store.recover_interrupted_runs() == [interrupted["run_id"]]
    assert store.get_run(interrupted["run_id"])["status"] == "interrupted"

    resumed = pipeline.run(question)
    assert resumed["run_id"] == interrupted["run_id"]
    assert resumed["duplicate"] is True
    assert resumed["status"] == "awaiting_approval"
    assert counts == {
        "planner": 1,
        "retriever": 1,
        "metric_tools": 1,
        "analyst": 1,
        "reviewer": 1,
    }


def test_failed_run_is_persisted(tmp_path: Path) -> None:
    settings = _settings(tmp_path, retries=2)
    store = Store(settings)
    store.ingest_sample_data()
    transport = _mock_transport_sequence([httpx.Response(503, text="down"), httpx.Response(503, text="down")])
    llm = LLMClient(settings, transport=transport, sleep_fn=lambda _: None)
    pipeline = WorkflowPipeline(store=store, llm=llm, settings=settings)

    with pytest.raises(LLMError):
        pipeline.run("What is the partner channel approval requirement?")

    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert "503" in (runs[0]["error_message"] or "")


def test_empty_corpus_raises_actionable_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    pipeline = WorkflowPipeline(store=store, settings=settings)
    with pytest.raises(ValidationError, match="Upload BI data"):
        pipeline.run("What is the quarterly revenue?")
