"""Phase 4 tests: 429 retry/pacing, secret-safe logs, interrupted runs, CSV conflicts, e2e, scale."""
from __future__ import annotations

import csv
import json
import logging
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agents import (
    AnalystOutput,
    EvidenceItem,
    Finding,
    LLMClient,
    LLMError,
    PlanOutput,
    WorkflowPipeline,
    _detect_cross_doc_conflicts,
    _numbers_in_text,
    validate_computed_metrics,
    validate_findings_grounding,
)
from api import create_app
from config import Settings
from evaluate import score_case, score_validation_case, write_evaluation_md
from search import BM25Index
from store import Store


def _settings(tmp_path: Path, retries: int = 3) -> Settings:
    return Settings(
        llm_base_url="https://mock.local/v1",
        llm_api_key="super-secret-token-xyz",
        llm_model="test-model",
        db_path=tmp_path / "phase4.db",
        max_retries=retries,
        retry_backoff=0.1,
    )


def test_reviewed_evaluation_answers_match_sample_data() -> None:
    root = Path(__file__).resolve().parent.parent
    cases = json.loads((root / "data" / "test_cases.json").read_text(encoding="utf-8"))
    with (root / "data" / "records.csv").open(encoding="utf-8-sig", newline="") as csv_file:
        rows = list(csv.DictReader(csv_file))

    march = [row for row in rows if row["period"] == "2026-03"]
    march_revenue = sum((Decimal(row["revenue"]) for row in march), Decimal("0"))
    west_revenue = sum(
        (Decimal(row["revenue"]) for row in march if row["region"] == "West"),
        Decimal("0"),
    )
    march_cost = sum((Decimal(row["cost"]) for row in march), Decimal("0"))
    margin = ((march_revenue - march_cost) / march_revenue * 100).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    assert len(cases) >= 15
    assert all(case.get("expected_answer") for case in cases)
    assert sum(case["expect_answerable"] for case in cases if case.get("case_type", "question") != "validation") >= 15
    assert any(not case["expect_answerable"] for case in cases)
    assert any(case.get("case_type") == "validation" for case in cases)
    assert any(case.get("expect_conflict") for case in cases)
    by_id = {case["id"]: case for case in cases}

    def total(field: str, **filters: str) -> Decimal:
        return sum(
            (
                Decimal(row[field])
                for row in rows
                if all(row[key] == value for key, value in filters.items())
            ),
            Decimal("0"),
        )

    def has_expected(case_id: str, value: object) -> bool:
        return str(value) in by_id[case_id]["expected_answer"].replace(",", "")

    assert has_expected("TC-001", march_revenue)
    assert has_expected("TC-002", west_revenue)
    assert has_expected("TC-003", total("units", period="2026-02", region="North"))
    assert has_expected("TC-004", total("revenue", period="2026-02", product="Analytics Platform"))
    assert has_expected("TC-004", total("revenue", period="2026-02", product="Process Automation"))
    assert has_expected("TC-006", total("revenue", period="2026-03", region="East", product="Data Services"))
    assert has_expected("TC-007", march_revenue)
    assert has_expected("TC-007", march_cost)
    assert has_expected("TC-007", f"{margin}%")
    assert has_expected("TC-008", total("revenue", period="2026-01", region="North", product="Analytics Platform"))
    assert has_expected("TC-008", total("revenue", period="2026-03", region="North", product="Analytics Platform"))
    assert has_expected("TC-009", (total("revenue", region="North") / 6).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    assert has_expected("TC-011", total("cost", period="2026-03", channel="Direct"))
    assert has_expected("TC-012", total("revenue", period="2026-02", region="North"))
    assert has_expected("TC-012", total("revenue", period="2026-02", region="South"))
    assert has_expected("TC-014", total("revenue", period="2026-03", region="West", product="Analytics Platform"))
    assert has_expected("TC-015", total("revenue", period="2026-03", region="South", product="Process Automation"))
    assert has_expected("TC-020", west_revenue)


def test_heldout_expected_answers_match_sample_data() -> None:
    root = Path(__file__).resolve().parent.parent
    cases = json.loads((root / "data" / "heldout_test_cases.json").read_text(encoding="utf-8"))
    with (root / "data" / "records.csv").open(encoding="utf-8-sig", newline="") as csv_file:
        rows = list(csv.DictReader(csv_file))

    march = [row for row in rows if row["period"] == "2026-03"]
    channel_revenue: dict[str, Decimal] = {}
    for row in march:
        channel_revenue[row["channel"]] = channel_revenue.get(row["channel"], Decimal(0)) + Decimal(row["revenue"])
    expected_by_channel = {
        "Direct": Decimal("496000.00"),
        "Partner": Decimal("282000.00"),
        "Digital": Decimal("257000.00"),
    }
    assert channel_revenue == expected_by_channel

    for region, expected_average in (("North", Decimal("78500.00")), ("South", Decimal("62500.00"))):
        selected = [row for row in march if row["region"] == region]
        average = sum((Decimal(row["cost"]) for row in selected), Decimal(0)) / len(selected)
        assert average == expected_average

    february_units = {
        product: sum(
            int(row["units"])
            for row in rows
            if row["period"] == "2026-02" and row["product"] == product
        )
        for product in ("Analytics Platform", "Data Services", "Process Automation")
    }
    assert february_units == {
        "Analytics Platform": 830,
        "Data Services": 867,
        "Process Automation": 1085,
    }

    by_id = {case["id"]: case for case in cases}
    assert len(cases) == 4
    assert all(case["id"].startswith("HO-") for case in cases)
    assert "496000.00" in by_id["HO-001"]["expected_answer"]
    assert "282000.00" in by_id["HO-001"]["expected_answer"]
    assert "257000.00" in by_id["HO-001"]["expected_answer"]
    assert "78500.00" in by_id["HO-002"]["expected_answer"]
    assert "62500.00" in by_id["HO-002"]["expected_answer"]
    assert "97000.00" in by_id["HO-003"]["expected_answer"]
    assert "120000.00" in by_id["HO-003"]["expected_answer"]
    assert by_id["HO-003"]["setup_document"].find("120000.00") >= 0
    assert by_id["HO-004"]["expect_answerable"] is False


def test_heldout_conflict_fixture_uses_ingestible_document_id(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    cases = json.loads((root / "data" / "heldout_test_cases.json").read_text(encoding="utf-8"))
    conflict_case = next(case for case in cases if case["id"] == "HO-003")
    result = Store(_settings(tmp_path)).ingest_document(
        "HO-003.md",
        conflict_case["setup_document"].encode("utf-8"),
    )
    assert result["doc_id"] == "BI-HOCONFLICT"
    assert result["doc_id"] in conflict_case["expected_sources"]


def test_metric_filters_accept_month_names_and_month_ranges(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    pipeline = WorkflowPipeline(store=store, settings=settings)

    march = pipeline._calculate_metric(
        {"metric": "sum_revenue", "filters": {"period": "March 2026"}},
        "METRIC-MARCH",
    )
    north_average = pipeline._calculate_metric(
        {"metric": "average_revenue", "filters": {"region": "North", "period": "Jan-Mar 2026"}},
        "METRIC-NORTH-AVERAGE",
    )

    assert march["result"]["value"] == "1035000.00"
    assert march["result"]["row_count"] == 8
    assert north_average["result"]["value"] == "125166.67"
    assert north_average["result"]["row_count"] == 6
    iso_range_average = pipeline._calculate_metric(
        {
            "metric": "average_revenue",
            "filters": {"region": "North", "period": "2026-01 to 2026-03"},
        },
        "METRIC-NORTH-ISO-RANGE",
    )
    assert iso_range_average["result"]["value"] == "125166.67"
    assert iso_range_average["result"]["row_count"] == 6
    abbreviated_list_average = pipeline._calculate_metric(
        {
            "metric": "average_revenue",
            "filters": {"region": "North", "period": "Jan-26,Feb-26,Mar-26"},
        },
        "METRIC-NORTH-ABBREVIATED-LIST",
    )
    assert abbreviated_list_average["result"]["value"] == "125166.67"
    assert abbreviated_list_average["result"]["row_count"] == 6


def test_average_comparison_expands_missing_region_from_question(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "north-only",
                                    "type": "function",
                                    "function": {
                                        "name": "calculate_bi_metric",
                                        "arguments": json.dumps(
                                            {
                                                "metric": "average_cost",
                                                "filters": {
                                                    "region": "North",
                                                    "period": "March 2026",
                                                },
                                            }
                                        ),
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
        )

    llm = LLMClient(
        settings,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
    )
    pipeline = WorkflowPipeline(store=store, llm=llm, settings=settings)
    results, _tool_log = pipeline._run_metric_tools(
        "Compare average cost per record for North and South in March 2026.",
        "",
        PlanOutput(goal="Compare regional average cost", subqueries=["North and South March cost"], needs_csv=True),
    )

    assert [result["arguments"]["filters"]["region"] for result in results] == ["North", "South"]
    assert [result["result"]["value"] for result in results] == ["78500.00", "62500.00"]


def test_combined_dimension_filter_matches_contained_product_name(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    pipeline = WorkflowPipeline(store=store, settings=settings)

    result = pipeline._calculate_metric(
        {
            "metric": "sum_revenue",
            "filters": {
                "product": "West Data Services",
                "period": "March 2026",
            },
        },
        "METRIC-COMBINED-FILTER",
    )

    assert result["result"]["value"] == "173000.00"
    assert result["source_ids"] == ["REC-016"]


def test_average_cost_comparison_filters_regions_in_march(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    pipeline = WorkflowPipeline(store=store, settings=settings)

    north = pipeline._calculate_metric(
        {
            "metric": "average_cost",
            "filters": {"region": "North", "period": "March 2026"},
        },
        "METRIC-NORTH-COST",
    )
    south = pipeline._calculate_metric(
        {
            "metric": "average_cost",
            "filters": {"region": "South", "period": "March 2026"},
        },
        "METRIC-SOUTH-COST",
    )

    assert north["result"]["value"] == "78500.00"
    assert north["result"]["row_count"] == 2
    assert south["result"]["value"] == "62500.00"
    assert south["result"]["row_count"] == 2


def test_period_change_is_computed_and_years_are_not_metric_values(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    pipeline = WorkflowPipeline(store=store, settings=settings)

    result = pipeline._calculate_metric(
        {
            "metric": "period_change_revenue",
            "filters": {
                "region": "North",
                "product": "Analytics Platform",
                "period": "Jan-Mar 2026",
            },
        },
        "METRIC-TREND",
    )
    analyst = AnalystOutput(
        summary=(
            "North Analytics Platform revenue decreased from 223000.00 in January 2026 "
            "to 136000.00 in March 2026, a decrease of 87000.00."
        ),
        findings=[
            Finding(
                claim="Revenue decreased 87000.00 from 223000.00 to 136000.00.",
                source_ids=["METRIC-TREND"],
                metric_ids=["METRIC-TREND"],
                status="supported",
            )
        ],
    )
    checked, flags = validate_computed_metrics(analyst, [result])

    assert result["result"] == {
        "metric": "period_change_revenue",
        "from_period": "2026-01",
        "from_value": "223000.00",
        "to_period": "2026-03",
        "to_value": "136000.00",
        "value": "87000.00",
        "change": "-87000.00",
        "direction": "decreased",
        "row_count": 3,
    }
    assert checked.findings[0].status == "supported"
    assert flags == []


def test_reviewer_accepts_row_calculations_and_raw_cited_values_but_flags_wrong_totals(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    records = store.list_records()
    record_by_id = {record["record_id"]: record for record in records}
    metric = WorkflowPipeline(store=store, settings=settings)._calculate_metric(
        {
            "metric": "group_revenue",
            "filters": {"period": "March 2026"},
            "group_by": "region",
        },
        "METRIC-REGION",
    )
    evidence = [
        EvidenceItem(
            source_id=record_id,
            source_type="record",
            doc_id="records.csv",
            title=f"{record_by_id[record_id]['region']} {record_by_id[record_id]['product']}",
            content=" ".join(f"{key} {value}" for key, value in record_by_id[record_id].items()),
            score=1.0,
        )
        for record_id in ("REC-016", "REC-020", "REC-017")
    ]
    evidence.append(
        EvidenceItem(
            source_id="METRIC-REGION",
            source_type="metric",
            doc_id="computed_metrics",
            title="revenue_by_region",
            content=json.dumps(metric["result"]),
            score=0.0,
        )
    )
    analyst = AnalystOutput(
        summary="West March revenue totaled 332000.00.",
        findings=[
            Finding(
                claim="West region total revenue was 332000.00.",
                source_ids=["REC-016", "REC-020"],
                status="supported",
            )
        ],
    )

    grounded, grounding_flags = validate_findings_grounding(
        analyst.findings,
        evidence,
        metric_results=[metric],
        all_records=records,
    )
    checked, metric_flags = validate_computed_metrics(
        analyst.model_copy(update={"findings": grounded}),
        [metric],
        evidence,
        records,
    )
    wrong_claim = analyst.model_copy(
        update={
            "findings": [
                Finding(
                    claim="West region total revenue was 999999.00.",
                    source_ids=["REC-016", "REC-020"],
                    status="supported",
                )
            ]
        }
    )
    wrong_checked, wrong_flags = validate_computed_metrics(
        wrong_claim,
        [metric],
        evidence,
        records,
    )

    assert grounding_flags == []
    assert metric_flags == []
    assert checked.findings[0].status == "supported"
    assert wrong_checked.findings[0].status == "uncertain"
    assert any("999999" in flag.reason for flag in wrong_flags)
    assert _numbers_in_text("159000.00 equals 1.59E+5, record #C001 in 2026") == {"1.59E+5"}

    comparison = AnalystOutput(
        summary="Process Automation revenue exceeded Analytics Platform by 67000.00.",
        findings=[
            Finding(
                claim="The revenue difference was 67000.00.",
                source_ids=["METRIC-PRODUCTS"],
                metric_ids=["METRIC-PRODUCTS"],
                status="supported",
            )
        ],
    )
    compared, difference_flags = validate_computed_metrics(
        comparison,
        [{
            "metric_id": "METRIC-PRODUCTS",
            "result": {
                "metric": "revenue_by_product",
                "groups": [
                    {"group": "Analytics Platform", "value": "245000.00"},
                    {"group": "Process Automation", "value": "312000.00"},
                ],
            },
        }],
    )
    assert compared.findings[0].status == "supported"
    assert difference_flags == []


def test_metric_conflict_check_ignores_rows_outside_metric_filters(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    records = store.list_records()
    record_by_id = {record["record_id"]: record for record in records}
    metric_result = WorkflowPipeline(store=store, settings=settings)._calculate_metric(
        {
            "metric": "period_change_revenue",
            "filters": {
                "region": "North",
                "product": "Analytics Platform",
                "period": "Jan-Mar 2026",
            },
        },
        "METRIC-TREND",
    )

    def evidence_for(record: dict) -> EvidenceItem:
        content = " ".join(f"{key} {value}" for key, value in record.items())
        return EvidenceItem(
            source_id=record["record_id"],
            source_type="record",
            doc_id="records.csv",
            title=f"{record['region']} {record['product']} {record['period']}",
            content=content,
            score=1.0,
        )

    outside_scope = [
        evidence_for(record_by_id[record_id])
        for record_id in ("REC-003", "REC-009", "REC-012", "REC-015", "REC-020")
    ]
    metric_evidence = EvidenceItem(
        source_id="METRIC-TREND",
        source_type="metric",
        doc_id="computed_metrics",
        title="period_change_revenue",
        content=json.dumps(metric_result["result"]),
        score=0.0,
    )
    findings = [
        Finding(
            claim="North Analytics Platform revenue decreased across the selected periods.",
            source_ids=["METRIC-TREND"],
            metric_ids=["METRIC-TREND"],
            status="supported",
        )
    ]
    question = "How did North Analytics Platform revenue change from January to March 2026?"

    flags, conflicts = _detect_cross_doc_conflicts(
        question,
        [*outside_scope, metric_evidence],
        findings,
        [metric_result],
        records,
    )

    assert flags == []
    assert conflicts == []

    missing_source_record = {
        "record_id": "REC-021",
        "region": "North",
        "product": "Analytics Platform",
        "channel": "Direct",
        "period": "2026-02",
        "revenue": "100000.00",
        "units": "250",
        "cost": "60000.00",
        "owner": "Team A",
        "updated_at": "2026-03-01",
        "source_file": "extra.csv",
    }
    missing_row_flags, missing_row_conflicts = _detect_cross_doc_conflicts(
        question,
        [*outside_scope, evidence_for(missing_source_record), metric_evidence],
        findings,
        [metric_result],
        [*records, missing_source_record],
    )
    assert missing_row_flags
    assert missing_row_conflicts
    assert "REC-021" in missing_row_conflicts[0]


def test_conflict_detection_respects_report_metric_and_dimension_scope(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    store = Store(settings)
    store.ingest_sample_data()
    records = store.list_records()
    pipeline = WorkflowPipeline(store=store, settings=settings)
    channel_metric = pipeline._calculate_metric(
        {
            "metric": "group_revenue",
            "filters": {"period": "March 2026"},
            "group_by": "channel",
        },
        "METRIC-CHANNELS",
    )
    report = EvidenceItem(
        source_id="BI-CONFLICT#C001",
        source_type="chunk",
        doc_id="BI-CONFLICT",
        title="March West Revenue",
        content="The March 2026 West region revenue was 999999.00.",
        score=1.0,
    )
    channel_evidence = EvidenceItem(
        source_id="METRIC-CHANNELS",
        source_type="metric",
        doc_id="computed_metrics",
        title="revenue_by_channel",
        content=json.dumps(channel_metric["result"]),
        score=0.0,
    )
    channel_findings = [
        Finding(
            claim="Direct revenue was 496000.00 and Partner revenue was 282000.00.",
            source_ids=["METRIC-CHANNELS"],
            metric_ids=["METRIC-CHANNELS"],
            status="supported",
        )
    ]
    flags, conflicts = _detect_cross_doc_conflicts(
        "Which channel had the highest revenue in March 2026?",
        [report, channel_evidence],
        channel_findings,
        [channel_metric],
        records,
    )
    assert flags == []
    assert conflicts == []

    region_metric = pipeline._calculate_metric(
        {
            "metric": "group_revenue",
            "filters": {"period": "March 2026"},
            "group_by": "region",
        },
        "METRIC-REGIONS",
    )
    region_evidence = EvidenceItem(
        source_id="METRIC-REGIONS",
        source_type="metric",
        doc_id="computed_metrics",
        title="revenue_by_region",
        content=json.dumps(region_metric["result"]),
        score=0.0,
    )
    conflicting_findings = [
        Finding(
            claim="The report states West region revenue was 999999.00.",
            source_ids=["BI-CONFLICT#C001"],
            status="supported",
        ),
        Finding(
            claim="Computed West region revenue was 332000.00.",
            source_ids=["METRIC-REGIONS"],
            metric_ids=["METRIC-REGIONS"],
            status="supported",
        ),
    ]
    conflict_flags, conflicts = _detect_cross_doc_conflicts(
        "What was West region revenue in March 2026 according to the report and source rows?",
        [report, region_evidence],
        conflicting_findings,
        [region_metric],
        records,
    )
    assert conflict_flags
    assert any("cross-document conflict" in conflict.casefold() for conflict in conflicts)


@pytest.mark.parametrize("return_metric_call", [True, False])
def test_unavailable_metric_data_abstains_without_failing_run(
    tmp_path: Path,
    return_metric_call: bool,
) -> None:
    cfg = _settings(tmp_path)
    store = Store(cfg)
    store.ingest_sample_data()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("tools"):
            tool_name = body["tools"][0]["function"]["name"]
            if tool_name == "retrieve_evidence":
                calls = [{
                    "id": "retrieve",
                    "type": "function",
                    "function": {
                        "name": "retrieve_evidence",
                        "arguments": json.dumps({"query": "December 2027 revenue", "top_k": 5}),
                    },
                }]
            elif return_metric_call:
                calls = [{
                    "id": "metric",
                    "type": "function",
                    "function": {
                        "name": "calculate_bi_metric",
                        "arguments": json.dumps({
                            "metric": "sum_revenue",
                            "filters": {"period": "December 2027"},
                        }),
                    },
                }]
            else:
                calls = []
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "tool_calls": calls}}]},
            )

        content = {
            "goal": "Check future period revenue",
            "subqueries": ["December 2027 revenue"],
            "needs_csv": True,
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(content)}}]},
        )

    llm = LLMClient(cfg, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None)
    pipeline = WorkflowPipeline(store=store, llm=llm, settings=cfg)

    result = pipeline.run("What is revenue for December 2027?")

    assert result["status"] == "awaiting_approval"
    assert result["findings"]["answerable"] is False
    assert result["findings"]["findings"] == []
    assert "Insufficient data" in result["findings"]["summary"]
    assert result["review"]["overall_status"] == "insufficient_evidence"
    assert result["attempt_count"] == 3
    assert llm.call_count == 3


def test_evaluation_scores_required_conflict_and_invalid_csv(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    cases = json.loads((root / "data" / "test_cases.json").read_text(encoding="utf-8"))
    conflict_case = next(case for case in cases if case.get("expect_conflict"))
    evidence = [
        {"source_id": source_id}
        for source_id in ("BI-CONFLICT#C001", "REC-016", "REC-020", "METRIC-001")
    ]
    result = {
        "run_id": "RUN-EVAL",
        "question": conflict_case["question"],
        "evidence": evidence,
        "metric_results": [{"source_ids": ["REC-016", "REC-020"]}],
        "findings": {
            "answerable": True,
            "summary": "West was 332000.00 in computed rows but 999999.00 in the report; conflict.",
            "findings": [{
                "claim": "West revenue differs: 332000.00 versus 999999.00.",
                "source_ids": ["BI-CONFLICT#C001", "REC-016", "REC-020"],
            }],
        },
        "review": {
            "conflicts": [],
            "flags": [{"reason": "Low term overlap with a cited source."}],
        },
    }

    assert score_case(conflict_case, result)["outcome"] == "invalid_or_incomplete"
    result["review"] = {
        "overall_status": "needs_review",
        "conflicts": ["Document and metric values conflict"],
        "flags": [],
    }
    conflict_score = score_case(conflict_case, result)
    assert conflict_score["passed"] is True
    assert conflict_score["expected_verdict"] == "needs_review"
    assert conflict_score["verdict_correct"] is True
    result["review"]["overall_status"] = "pass"
    assert score_case(conflict_case, result)["verdict_correct"] is False
    result["review"]["overall_status"] = "needs_review"
    result["findings"]["findings"][0]["source_ids"].remove("BI-CONFLICT#C001")
    assert score_case(conflict_case, result)["passed"] is False

    unanswerable_case = next(case for case in cases if case["id"] == "TC-016")
    unanswerable_result = {
        "run_id": "RUN-ABSTAIN",
        "question": unanswerable_case["question"],
        "evidence": [],
        "findings": {"answerable": False, "summary": "No forecast data is available.", "findings": []},
        "review": {"overall_status": "insufficient_evidence"},
    }
    unanswerable_score = score_case(unanswerable_case, unanswerable_result)
    assert unanswerable_score["expected_verdict"] == "insufficient_evidence"
    assert unanswerable_score["verdict_correct"] is True

    validation_case = next(case for case in cases if case.get("case_type") == "validation")
    expected = validation_case["expected_validation"]
    assert score_validation_case(validation_case, expected)["passed"] is True
    assert score_validation_case(validation_case, {**expected, "records_total": 2})["passed"] is False


def test_evaluation_report_keeps_prior_round_results(tmp_path: Path) -> None:
    prior = [{
        "id": "TC-001",
        "category": "metric",
        "case_type": "question",
        "expected_answer": "Earlier expected answer",
        "expect_answerable": True,
        "manual_baseline_seconds": 60,
        "status": "awaiting_approval",
        "duration_ms": 1000,
        "attempt_count": 5,
        "retries": 0,
        "score": {
            "passed": True,
            "outcome": "pass",
            "answerable": True,
            "source_ok": True,
            "cited_ids": ["REC-013"],
            "missed_terms": [],
            "traceable": True,
            "review_status": "pass",
            "expected_verdict": "pass",
            "verdict_correct": True,
        },
    }]
    current = [{**prior[0], "expected_answer": "Current expected answer", "duration_ms": 2000}]
    heldout = {
        **current[0],
        "id": "HO-001",
        "case_type": "heldout",
        "expected_answer": "Held-out expected answer",
    }

    report_path = tmp_path / "EVALUATION.md"
    write_evaluation_md(
        [*current, heldout],
        report_path,
        call_pause=2.0,
        case_pause=3.0,
        round_label="Round 2",
        prior_rounds=[("Round 1", prior)],
    )

    report = report_path.read_text(encoding="utf-8")
    assert "Round 2" in report
    assert "Per-Case Results Preserved (Round 1)" in report
    assert "Earlier expected answer" not in report
    assert "TC-001 | metric | Current expected answer | pass | pass | pass | True" in report
    assert "Held-out Results (Reported Separately)" in report
    assert "HO-001 | Held-out expected answer | pass | pass | pass | True" in report
    assert "Verdict correctness (expected final review status)" in report
    assert "< 60000 ms" in report


def test_429_respects_retry_after_header_and_counts_rate_limits(tmp_path: Path) -> None:
    waits: list[float] = []
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, text="rate limited")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"goal": "find limit", "subqueries": ["rate limit"]})}}]},
        )

    client = LLMClient(
        _settings(tmp_path),
        transport=httpx.MockTransport(handler),
        sleep_fn=waits.append,
    )
    out = client.chat_json("sys", "user", PlanOutput)
    assert out.goal == "find limit"
    assert client.rate_limit_hits == 1
    assert client.retry_count == 1
    assert client.validation_retry_count == 0
    assert waits == [3.0]


def test_invalid_structured_output_retry_is_measured(tmp_path: Path) -> None:
    responses = [
        httpx.Response(200, json={"choices": [{"message": {"content": "{invalid json"}}]}),
        httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"goal": "find limit", "subqueries": ["rate limit"]})}}]},
        ),
    ]
    client = LLMClient(
        _settings(tmp_path),
        transport=httpx.MockTransport(lambda _request: responses.pop(0)),
        sleep_fn=lambda _: None,
    )

    result = client.chat_json("sys", "user", PlanOutput)

    assert result.goal == "find limit"
    assert client.call_count == 2
    assert client.retry_count == 1
    assert client.validation_retry_count == 1


def test_min_interval_pacing_spaces_requests(tmp_path: Path) -> None:
    waits: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"goal": "ok goal", "subqueries": ["q"]})}}]},
        )

    client = LLMClient(
        _settings(tmp_path),
        transport=httpx.MockTransport(handler),
        sleep_fn=waits.append,
        min_interval_seconds=2.5,
    )
    client.chat_json("sys", "u1", PlanOutput)
    client.chat_json("sys", "u2", PlanOutput)
    assert len(waits) == 1
    assert 0 < waits[0] <= 2.5


def test_api_key_never_appears_in_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key super-secret-token-xyz")

    client = LLMClient(_settings(tmp_path), transport=httpx.MockTransport(handler), sleep_fn=lambda _: None)
    with caplog.at_level(logging.WARNING, logger="bi_platform.agents"):
        with pytest.raises(LLMError):
            client.chat_completion([{"role": "user", "content": "test"}])
    assert "super-secret-token-xyz" not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_recover_interrupted_runs(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    store = Store(cfg)
    store.create_run("RUN-STUCK01", "hash1", "What is quarterly revenue?")
    recovered = store.recover_interrupted_runs(actor="startup")
    assert recovered == ["RUN-STUCK01"]
    run = store.get_run("RUN-STUCK01")
    assert run["status"] == "interrupted"
    assert "Interrupted" in (run["error_message"] or "")


def test_records_csv_included_in_conflict_detection() -> None:
    evidence = [
        EvidenceItem(
            source_id="BI-REPORT#C001",
            source_type="chunk",
            doc_id="BI-REPORT",
            title="North Analytics Platform Revenue",
            content="North Analytics Platform revenue was 125000.00 dollars.",
            score=12.0,
        ),
        EvidenceItem(
            source_id="REC-001",
            source_type="record",
            doc_id="records.csv",
            title="North Analytics Platform",
            content="REC-001 region North product Analytics Platform channel Direct period 2026-01 revenue 145000.00 units 420 cost 88000.00",
            score=11.0,
        ),
    ]
    findings = [
        Finding(claim="North Analytics Platform revenue was 125000.00 dollars.", source_ids=["BI-REPORT#C001"], status="supported")
    ]
    flags, conflicts = _detect_cross_doc_conflicts(
        "What is North Analytics Platform revenue?",
        evidence,
        findings,
    )
    assert flags and conflicts
    assert "records.csv" in conflicts[0]
    assert "REC-001" in conflicts[0]


def test_e2e_full_lifecycle_via_api(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    store = Store(cfg)
    # Seed a stuck run to verify recovery on API app startup
    store.create_run("RUN-BOOTSTUCK", "h0", "Stuck question?")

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
            content = json.dumps({"goal": "Check partner approval policy", "subqueries": ["partner channel report approval"], "needs_csv": False})
        elif "Analyst agent" in sys_prompt:
            content = json.dumps(
                {
                    "summary": "Partner channel reports require partner approval.",
                    "findings": [
                        {
                            "claim": "Partner channel reports require one partner approval.",
                            "source_ids": ["BI-POLICY#C001"],
                            "status": "supported",
                            "note": "Matches CSV record.",
                        },
                        {
                            "claim": "Partner channel reports require one partner approval.",
                            "source_ids": ["BI-POLICY#C001"],
                            "status": "supported",
                            "note": "Matches CSV record.",
                        },
                    ],
                    "answerable": True,
                    "limitations": [],
                }
            )
        else:
            content = json.dumps(
                {
                    "overall_status": "pass",
                    "verified_count": 2,
                    "flagged_count": 0,
                    "unsupported_count": 0,
                    "flags": [],
                    "conflicts": [],
                    "recommendation": "Ready for human approval.",
                }
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    pipe = WorkflowPipeline(store=store, llm=LLMClient(cfg, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None), settings=cfg)
    client = TestClient(create_app(settings=cfg, store=store, pipeline=pipe))

    # Interrupted run was recovered on startup
    assert client.get("/runs/RUN-BOOTSTUCK").json()["status"] == "interrupted"

    # Seed + upload custom doc + duplicate check
    assert client.post("/seed").status_code == 200
    extra = b"# BI-950: Custom Report Rule\n\nDocument ID: BI-950\n\nCustom report requires regional owner approval.\n"
    assert client.post("/upload", files={"file": ("BI-950.md", extra, "text/markdown")}).json()["status"] == "ingested"
    assert client.post("/upload", files={"file": ("BI-950.md", extra, "text/markdown")}).json()["status"] == "duplicate"

    # Full run -> inspect -> reject -> force rerun -> approve
    r1 = client.post("/runs", json={"question": "Which approval is required for partner channel reports?"})
    assert r1.status_code == 200
    rid1 = r1.json()["run_id"]
    assert client.post(f"/runs/{rid1}/review", json={"decision": "rejected", "reviewer": "lead", "comment": "Rerun check"}).status_code == 200

    r2 = client.post("/runs", json={"question": "Which approval is required for partner channel reports?", "force": True})
    assert r2.status_code == 200
    rid2 = r2.json()["run_id"]
    assert rid2 != rid1
    assert client.post(f"/runs/{rid2}/review", json={"decision": "approved", "reviewer": "lead", "comment": "Verified"}).status_code == 200

    m = client.get("/metrics").json()
    assert m["runs_total"] == 3
    assert m["runs_by_status"]["approved"] == 1
    assert m["runs_by_status"]["rejected"] == 1
    assert m["runs_by_status"]["interrupted"] == 1
    assert client.get("/health").json()["status"] == "ok"
    assert len(client.get("/audit").json()["audit_logs"]) >= 10


def test_scale_100_docs_and_500_csv_records(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    store = Store(cfg)

    t0 = time.perf_counter()
    for i in range(100):
        content = (
            f"# BI-S{i:03d}: Regional Performance Snapshot {i}\n\n"
            f"Document ID: BI-S{i:03d}\n\n"
            f"## Reporting Data\n"
            f"Region North product Analytics Platform monthly revenue is {1000 + i} dollars with {20 + i} units.\n\n"
            f"## Data Quality\n"
            f"Owner Team-{i % 10} confirms source row completeness for period 2026-11.\n"
        ).encode("utf-8")
        res = store.ingest_document(f"BI-S{i:03d}.md", content)
        assert res["status"] == "ingested"

    # Re-ingest 10 docs to confirm dedup at scale
    for i in range(10):
        content = (
            f"# BI-S{i:03d}: Regional Performance Snapshot {i}\n\n"
            f"Document ID: BI-S{i:03d}\n\n"
            f"## Reporting Data\n"
            f"Region North product Analytics Platform monthly revenue is {1000 + i} dollars with {20 + i} units.\n\n"
            f"## Data Quality\n"
            f"Owner Team-{i % 10} confirms source row completeness for period 2026-11.\n"
        ).encode("utf-8")
        assert store.ingest_document(f"BI-S{i:03d}.md", content)["status"] == "duplicate"

    csv_lines = ["record_id,region,product,channel,period,revenue,units,cost,owner,updated_at"]
    for i in range(500):
        csv_lines.append(
            f"REC-S{i:04d},Region-{i % 10},Product-{i % 20},Direct,2026-11,"
            f"{1000 + i},{10 + (i % 50)},{600 + i},Team-{i % 10},2026-12-01"
        )
    csv_res = store.ingest_csv("scale_records.csv", "\n".join(csv_lines).encode("utf-8"))
    assert csv_res["inserted"] == 500
    assert csv_res["duplicates"] == 0
    ingest_ms = (time.perf_counter() - t0) * 1000

    idx = BM25Index()
    t_idx = time.perf_counter()
    total_indexed = idx.build_from_store(store)
    index_ms = (time.perf_counter() - t_idx) * 1000

    assert store.stats()["documents"] == 100
    assert store.stats()["records"] == 500
    assert total_indexed == store.stats()["chunks"] + 500

    # Query 25 targets and measure recall + p95 latency
    latencies: list[float] = []
    hits_found = 0
    for i in range(0, 100, 4):
        tq = time.perf_counter()
        hits = idx.search(f"BI-S{i:03d} regional performance revenue {1000 + i}", top_k=6)
        latencies.append((time.perf_counter() - tq) * 1000)
        if any(h.doc_id == f"BI-S{i:03d}" for h in hits):
            hits_found += 1

    latencies.sort()
    p95_ms = latencies[int(len(latencies) * 0.95) - 1]
    assert hits_found == 25, f"Expected 25/25 recall at scale, got {hits_found}/25"
    assert p95_ms < 200.0, f"BM25 p95 query latency too high: {p95_ms:.2f} ms"
    print(f"\nSCALE: 100 docs + 500 CSV rows ingested in {ingest_ms:.1f}ms, indexed {total_indexed} entries in {index_ms:.1f}ms, recall=25/25, p95_query={p95_ms:.2f}ms")


def test_doc_expansion_includes_body_chunks_when_header_matches(tmp_path: Path) -> None:
    """When a query hits a document's #C001 metadata header, sibling body chunks are also retrieved."""
    from agents import PlanOutput, RetrieverTool

    cfg = _settings(tmp_path)
    store = Store(cfg)
    doc = (
        "# BI-777: Monthly Performance Report\n\n"
        "Document ID: BI-777\n"
        "Owner: Regional Operations\n"
        "Status: Approved\n\n"
        "## Revenue Summary\n"
        "March revenue totaled 125000 dollars for the North region.\n\n"
        "## Product Mix\n"
        "Analytics Platform contributed 82000 dollars of March revenue.\n\n"
        "## Data Quality\n"
        "All source rows were validated against the monthly reporting rules.\n\n"
        "## Actions\n"
        "The process owner approved the final report for export.\n"
    ).encode("utf-8")
    store.ingest_document("BI-777.md", doc)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    pipe = WorkflowPipeline(store=store, llm=LLMClient(cfg, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None), settings=cfg)
    retriever = RetrieverTool(store, default_top_k=3)
    plan = PlanOutput(goal="Explain BI-777", subqueries=["BI-777"], needs_csv=False)
    evidence, _ = pipe._retrieve_via_tool("Explain BI-777", plan, retriever)
    titles = {e.title for e in evidence if e.doc_id == "BI-777"}
    assert "Revenue Summary" in titles
    assert len(titles) >= 3
