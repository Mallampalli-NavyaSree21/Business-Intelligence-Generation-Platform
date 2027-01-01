"""Free-tier friendly evaluation runner over data/test_cases.json -> EVALUATION.md."""
from __future__ import annotations

import argparse
import json
import math
import time
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agents import LLMClient, WorkflowPipeline
from config import BASE_DIR, get_settings
from store import Store


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _norm_term(text: str) -> str:
    return text.lower().replace(",", "").replace("`", "").strip()


def _expected_verdict(case: dict[str, Any]) -> str | None:
    if case.get("case_type") == "validation":
        return None
    if case.get("expect_conflict") or case.get("category") == "conflict":
        return "needs_review"
    if not case.get("expect_answerable", False):
        return "insufficient_evidence"
    return "pass"


def _record_expected_verdict(record: dict[str, Any]) -> str | None:
    stored = (record.get("score") or {}).get("expected_verdict")
    if stored:
        return stored
    return _expected_verdict(
        {
            "case_type": record.get("case_type", "question"),
            "category": record.get("category", ""),
            "expect_conflict": record.get("category") == "conflict",
            "expect_answerable": record.get("expect_answerable", False),
        }
    )


def score_case(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Score one completed pipeline run strictly against its unchanged reference case."""
    findings_obj = result.get("findings") or {}
    findings_list = findings_obj.get("findings") or []
    summary = findings_obj.get("summary") or ""
    answerable = bool(findings_obj.get("answerable", False))
    evidence_ids = {e["source_id"] for e in (result.get("evidence") or [])}
    cited_ids = [sid for f in findings_list for sid in (f.get("source_ids") or [])]
    cited_doc_ids = {sid.split("#")[0] for sid in cited_ids}
    all_citations_valid = all(sid in evidence_ids for sid in cited_ids)
    metric_source_ids = {
        source_id
        for metric in result.get("metric_results") or []
        for source_id in metric.get("source_ids") or []
    }
    traceable = bool(
        result.get("run_id")
        and result.get("question") == case.get("question")
        and all_citations_valid
        and metric_source_ids.issubset(evidence_ids)
        and (answerable is False or len(cited_ids) > 0)
    )

    combined_text = _norm_term(
        summary + " " + " ".join(f"{f.get('claim', '')} {f.get('note', '')}" for f in findings_list)
    )
    expected_verdict = _expected_verdict(case)
    actual_verdict = (result.get("review") or {}).get("overall_status", "")
    verdict_correct = actual_verdict == expected_verdict

    if case["expect_answerable"]:
        matched_terms = [t for t in case["expected_terms"] if _norm_term(t) in combined_text]
        missed_terms = [t for t in case["expected_terms"] if _norm_term(t) not in combined_text]
        expected_sources = set(case["expected_sources"])
        cited_expected = sorted(s for s in expected_sources if s in cited_ids or s in cited_doc_ids)
        source_ok = (
            expected_sources.issubset(set(cited_ids) | cited_doc_ids)
            if case.get("expect_conflict", False)
            else bool(cited_expected)
        )
        term_ratio = len(matched_terms) / len(case["expected_terms"]) if case["expected_terms"] else 1.0
        review = result.get("review") or {}
        conflict_detected = bool(review.get("conflicts")) or any(
            "conflict" in str(flag.get("reason", "")).casefold()
            for flag in review.get("flags") or []
        )
        conflict_ok = not case.get("expect_conflict", False) or conflict_detected

        if not answerable:
            outcome = "false_negative"
            passed = False
        elif source_ok and len(missed_terms) == 0 and conflict_ok:
            outcome = "pass"
            passed = True
        else:
            outcome = "invalid_or_incomplete"
            passed = False

        return {
            "passed": passed,
            "outcome": outcome,
            "answerable": answerable,
            "source_ok": source_ok,
            "cited_expected": cited_expected,
            "cited_ids": sorted(set(cited_ids)),
            "matched_terms": matched_terms,
            "missed_terms": missed_terms,
            "term_ratio": round(term_ratio, 3),
            "traceable": traceable,
            "review_status": review.get("overall_status", ""),
            "expected_verdict": expected_verdict,
            "actual_verdict": actual_verdict,
            "verdict_correct": verdict_correct,
            "conflict_detected": conflict_detected,
            "missed_conflict": bool(case.get("expect_conflict", False) and not conflict_detected),
        }

    # Unanswerable case: must abstain or flag all findings unsupported/uncertain
    supported_claims = [f for f in findings_list if f.get("status") == "supported"]
    if not answerable or not supported_claims:
        outcome = "pass"
        passed = True
    else:
        outcome = "false_positive"
        passed = False

    return {
        "passed": passed,
        "outcome": outcome,
        "answerable": answerable,
        "source_ok": True,
        "cited_expected": [],
        "cited_ids": sorted(set(cited_ids)),
        "matched_terms": [],
        "missed_terms": [],
        "term_ratio": 1.0 if passed else 0.0,
        "traceable": traceable,
        "review_status": (result.get("review") or {}).get("overall_status", ""),
        "expected_verdict": expected_verdict,
        "actual_verdict": actual_verdict,
        "verdict_correct": verdict_correct,
    }


def score_validation_case(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    expected = case["expected_validation"]
    passed = (
        result.get("inserted") == expected["inserted"]
        and result.get("invalid_rows") == expected["invalid_rows"]
        and result.get("records_total") == expected["records_total"]
    )
    return {
        "passed": passed,
        "outcome": "pass" if passed else "invalid_or_incomplete",
        "answerable": True,
        "source_ok": passed,
        "cited_expected": [],
        "cited_ids": [],
        "matched_terms": [],
        "missed_terms": [] if passed else ["expected CSV validation result"],
        "term_ratio": 1.0 if passed else 0.0,
        "traceable": False,
        "review_status": "validation_passed" if passed else "validation_mismatch",
        "expected_verdict": None,
        "actual_verdict": None,
        "verdict_correct": None,
        "conflict_detected": False,
        "missed_conflict": False,
    }


def _summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    completed = [r for r in records if r["status"] in {"awaiting_approval", "validation_passed"}]
    failed = [r for r in records if r["status"] not in {"awaiting_approval", "validation_passed"}]
    passed = [r for r in completed if r["score"]["passed"]]
    fps = [r for r in completed if r["score"]["outcome"] == "false_positive"]
    fns = [r for r in completed if r["score"]["outcome"] == "false_negative"]
    invalids = [r for r in completed if r["score"]["outcome"] == "invalid_or_incomplete"]
    question_cases = [r for r in completed if r.get("case_type", "question") != "validation"]
    traceable = [r for r in question_cases if r["score"]["traceable"]]
    verdict_cases = [
        r for r in question_cases
        if _record_expected_verdict(r) is not None
        and (r.get("score") or {}).get("review_status") is not None
    ]
    verdict_correct = sum(
        (r.get("score") or {}).get("review_status", "") == _record_expected_verdict(r)
        for r in verdict_cases
    )
    durations_ms = [float(r["duration_ms"]) for r in records if r.get("duration_ms") is not None]
    total_attempts = sum(int(r.get("attempt_count", 0)) for r in records)
    total_retries = sum(int(r.get("retries", 0)) for r in records)
    invalid_output_retries = sum(int(r.get("invalid_output_retries", 0)) for r in records)
    total_429s = sum(int(r.get("rate_limit_hits", 0)) for r in records)
    manual_total_s = sum(float(r.get("manual_baseline_seconds", 0)) for r in completed)
    auto_total_s = sum(float(r.get("duration_ms", 0)) for r in completed) / 1000.0
    return {
        "total": total,
        "completed": len(completed),
        "failed": len(failed),
        "passed": len(passed),
        "fps": len(fps),
        "fns": len(fns),
        "invalids": len(invalids),
        "traceable": len(traceable),
        "verdict_cases": len(verdict_cases),
        "verdict_correct": verdict_correct,
        "verdict_pct": (verdict_correct / len(verdict_cases) * 100.0) if verdict_cases else 0.0,
        "completion_pct": (len(completed) / total * 100.0) if total else 0.0,
        "correctness_pct": (len(passed) / len(completed) * 100.0) if completed else 0.0,
        "trace_pct": (len(traceable) / len(question_cases) * 100.0) if question_cases else 0.0,
        "failure_pct": (len(failed) / total * 100.0) if total else 0.0,
        "total_attempts": total_attempts,
        "total_retries": total_retries,
        "invalid_output_retries": invalid_output_retries,
        "total_429s": total_429s,
        "retry_rate": (total_retries / total_attempts * 100.0) if total_attempts else 0.0,
        "avg_ms": (sum(durations_ms) / len(durations_ms)) if durations_ms else 0.0,
        "p95_ms": _percentile(durations_ms, 95),
        "manual_total_s": manual_total_s,
        "auto_total_s": auto_total_s,
        "time_reduction_pct": ((manual_total_s - auto_total_s) / manual_total_s * 100.0) if manual_total_s else 0.0,
    }


def write_evaluation_md(
    records: list[dict[str, Any]],
    out_path: Path,
    call_pause: float,
    case_pause: float,
    baseline_records: list[dict[str, Any]] | None = None,
    round_label: str = "Round 1",
    p95_threshold_ms: float = 60000.0,
    prior_rounds: list[tuple[str, list[dict[str, Any]]]] | None = None,
) -> None:
    heldout_records = [r for r in records if r.get("case_type") == "heldout"]
    core_records = [r for r in records if r.get("case_type") != "heldout"]
    cur = _summarize(core_records)
    heldout_summary = _summarize(heldout_records) if heldout_records else None
    if prior_rounds:
        baseline_records = prior_rounds[-1][1]
    history = [
        (
            label,
            _summarize(
                [item for item in items if item.get("case_type") != "heldout"]
            ),
        )
        for label, items in (prior_rounds or [])
    ]
    answerable_count = sum(
        1 for item in core_records
        if item.get("case_type", "question") != "validation" and item["expect_answerable"]
    )
    unanswerable_count = sum(
        1 for item in core_records
        if item.get("case_type", "question") != "validation" and not item["expect_answerable"]
    )
    validation_count = sum(1 for item in core_records if item.get("case_type") == "validation")
    lines = [
        "# Evaluation Results",
        "",
        f"Latest measured round: **{round_label}** (`{datetime.now(timezone.utc).isoformat()}`)",
        f"Reviewed test set: `data/test_cases.json` ({cur['total']} cases: {answerable_count} answerable, {unanswerable_count} unanswerable, {validation_count} validation).",
        (
            f"Held-out set: `data/heldout_test_cases.json` ({len(heldout_records)} cases, reported separately)."
            if heldout_records else ""
        ),
        f"LLM pacing: {call_pause}s minimum between HTTP requests; {case_pause}s between cases.",
        "Database: fresh temporary SQLite database seeded from the checked-in BI documents and 20 CSV rows; validation uses isolated temporary databases.",
        "",
        "> Manual baseline seconds in the test set are assumed estimates, not measurements from a timed human study.",
        "",
        "## Summary Metrics vs Targets",
        "",
    ]

    all_rounds = history + [(round_label, cur)]
    round_labels = [label for label, _summary in all_rounds]
    lines.extend([
        "| Metric | Target | " + " | ".join(round_labels) + " | Status |",
        "| --- | --- | " + " | ".join("---" for _ in round_labels) + " | --- |",
    ])
    metric_rows = [
        ("Workflow completion", "90%+", lambda data: f"{data['completed']}/{data['total']} ({data['completion_pct']:.1f}%)"),
        ("Correctness (terms + expected source/conflict)", "90%+", lambda data: f"{data['passed']}/{data['completed']} ({data['correctness_pct']:.1f}%)"),
        ("Traceability (completed question cases)", "100%", lambda data: f"{data['traceable']} ({data['trace_pct']:.1f}%)"),
        ("Verdict correctness (expected final review status)", "100%", lambda data: f"{data['verdict_correct']}/{data['verdict_cases']} ({data['verdict_pct']:.1f}%)"),
        ("False positives / negatives / incomplete", "record", lambda data: f"{data['fps']} / {data['fns']} / {data['invalids']}"),
        ("Success / failure rate", "record", lambda data: f"{data['completion_pct']:.1f}% / {data['failure_pct']:.1f}%"),
        ("Retry rate (retries / HTTP attempts), 429 hits", "record", lambda data: f"{data['total_retries']}/{data['total_attempts']} ({data['retry_rate']:.1f}%), {data['total_429s']}"),
        ("Invalid structured-output retries", "record", lambda data: str(data["invalid_output_retries"])),
        ("Avg / p95 processing time", "record", lambda data: f"{data['avg_ms']:.0f} ms / {data['p95_ms']:.0f} ms"),
        (f"End-to-end p95 vs threshold (< {p95_threshold_ms:.0f} ms)", "target", lambda data: f"{data['p95_ms']:.0f} ms"),
        ("Time reduction vs assumed baseline (not measured)", "25%+", lambda data: f"{data['auto_total_s']:.1f}s vs {data['manual_total_s']:.0f}s ({data['time_reduction_pct']:.1f}%)"),
    ]
    for name, target, format_value in metric_rows:
        values = [format_value(data) for _label, data in all_rounds]
        if name == "Workflow completion":
            status = "PASS" if cur["completion_pct"] >= 90 else "BELOW TARGET"
        elif name == "Correctness (terms + expected source/conflict)":
            status = "PASS" if cur["correctness_pct"] >= 90 else "BELOW TARGET"
        elif name == "Traceability (completed question cases)":
            status = "PASS" if cur["trace_pct"] == 100 else "BELOW TARGET"
        elif name.startswith("Verdict correctness"):
            status = "PASS" if cur["verdict_pct"] == 100 else "BELOW TARGET"
        elif name.startswith("End-to-end p95"):
            status = "PASS" if cur["p95_ms"] < p95_threshold_ms else "BELOW TARGET"
        elif name.startswith("Time reduction"):
            status = "PASS" if cur["time_reduction_pct"] >= 25 else "BELOW TARGET"
        else:
            status = "Recorded"
        lines.append("| " + " | ".join([name, target, *values, status]) + " |")

    lines.extend([
        "",
        f"## Error Breakdown ({round_label})",
        "",
        f"- **False positives** (answered an unanswerable case): **{cur['fps']}**",
        f"- **False negatives** (marked an answerable case unanswerable): **{cur['fns']}**",
        f"- **Invalid / incomplete answers** (missing expected term/source or required conflict): **{cur['invalids']}**",
        f"- **Missed expected conflicts:** **{sum(bool(r['score'].get('missed_conflict')) for r in records)}**",
        f"- **Invalid structured-output retries:** **{cur['invalid_output_retries']}**",
        f"- **Workflow failures** (exceptions / HTTP outage after retries): **{cur['failed']}**",
        "- **Verdict correctness** is scored separately from answer correctness: answerable cases expect `pass`, conflict cases `needs_review`, and unanswerable cases `insufficient_evidence`.",
        "- Expected answer text in `data/test_cases.json` was not changed after Round 1. Conflict scoring was tightened after Round 1 to require an explicit conflict and all declared expected sources; Round 5 adds verdict scoring without changing the answer-correctness rule.",
        "- HO-003's new held-out document ID fixture was corrected after the initial Round 5 run because ingestion normalized the compound ID; its expected answer text was unchanged.",
        "",
        "## Scoring Rules",
        "",
        "- **Answerable question case**: `PASS` iff `answerable=true`, at least one expected source is cited, and every expected term appears in summary/findings; conflict cases additionally require a reviewer conflict/flag.",
        "- **Unanswerable (`TC-016`–`TC-018`)**: `PASS` iff `answerable=false` or zero findings are marked `supported`.",
        "- **Bad-data validation**: expected inserted count, row-numbered invalid-row error and persisted record count must match in an isolated temporary DB.",
        "- **Traceability**: run ID and input question must match; all finding citations and metric source rows must exist in run evidence.",
        f"- **End-to-end p95 evaluation threshold**: {p95_threshold_ms:.0f} ms, defined here for this evaluation (not a pre-existing SLA).",
        "",
        f"## Per-Case Results ({round_label})",
        "",
        "| Case | Category | Expected answer | Outcome | Expected verdict | Actual verdict | Verdict correct | Sources cited | Time (s) | HTTP attempts / retries | Misses / error |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])

    for r in core_records:
        exp_label = str(r["expected_answer"]).replace("|", "/")
        if r["status"] not in {"awaiting_approval", "validation_passed"}:
            lines.append(
                f"| {r['id']} | {r['category']} | {exp_label} | fail | — | — | — | — | "
                f"{r.get('duration_ms', 0)/1000:.1f} | {r.get('attempt_count', 0)} / {r.get('retries', 0)} | "
                f"{(r.get('error') or '')[:80].replace('|', '/')} |"
            )
            continue
        sc = r["score"]
        act_label = sc.get("review_status") or ("answered" if sc["answerable"] else "abstained")
        sources_str = ", ".join(sc.get("cited_ids", [])[:6]) or "none"
        notes = ", ".join(sc["missed_terms"]) if sc["missed_terms"] else (r.get("error") or "—")
        lines.append(
            f"| {r['id']} | {r['category']} | {exp_label} | {sc['outcome']} | "
            f"{sc.get('expected_verdict') or '—'} | {act_label} | {sc.get('verdict_correct', '—')} | "
            f"{sources_str} | {r['duration_ms']/1000:.1f} | {r['attempt_count']} / {r['retries']} | "
            f"{notes.replace('|', '/')} |"
        )

    round4_records = next(
        (items for label, items in (prior_rounds or []) if label.casefold() == "round 4"),
        None,
    )
    if round4_records:
        target_ids = {
            "TC-001", "TC-002", "TC-003", "TC-004", "TC-006", "TC-007",
            "TC-008", "TC-009", "TC-011", "TC-012", "TC-014", "TC-015", "TC-020",
        }
        lines.extend([
            "",
            "## Exact Round 4 Reviewer Flag Reasons (Preserved)",
            "",
            "| Case | Exact Round 4 reasons |",
            "| --- | --- |",
        ])
        for record in round4_records:
            if record["id"] not in target_ids:
                continue
            reasons = list(dict.fromkeys(
                flag.get("reason", "")
                for flag in record.get("review_flags") or []
                if flag.get("reason")
            ))
            reason_text = "<br>".join(reason.replace("|", "/") for reason in reasons) or "No flags recorded."
            lines.append(f"| {record['id']} | {reason_text} |")

    if heldout_records and heldout_summary is not None:
        lines.extend([
            "",
            "## Held-out Results (Reported Separately)",
            "",
            f"- Completion: {heldout_summary['completed']}/{heldout_summary['total']} ({heldout_summary['completion_pct']:.1f}%).",
            f"- Answer correctness: {heldout_summary['passed']}/{heldout_summary['completed']} ({heldout_summary['correctness_pct']:.1f}%).",
            f"- Verdict correctness: {heldout_summary['verdict_correct']}/{heldout_summary['verdict_cases']} ({heldout_summary['verdict_pct']:.1f}%).",
            "",
            "| Case | Expected answer | Outcome | Expected verdict | Actual verdict | Verdict correct |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for record in heldout_records:
            score = record["score"]
            lines.append(
                f"| {record['id']} | {str(record['expected_answer']).replace('|', '/')} | "
                f"{score.get('outcome', 'failed')} | {score.get('expected_verdict') or '—'} | "
                f"{score.get('review_status') or '—'} | {score.get('verdict_correct', False)} |"
            )

    archived_rounds = prior_rounds or (
        [("Earlier round", baseline_records)] if baseline_records else []
    )
    for label, archived_records in archived_rounds:
        core_archive = [
            record for record in archived_records
            if record.get("case_type") != "heldout"
        ]
        heldout_archive = [
            record for record in archived_records
            if record.get("case_type") == "heldout"
        ]
        lines.extend([
            "",
            f"## Per-Case Results Preserved ({label})",
            "",
            "| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |",
            "| --- | --- | --- | --- | --- |",
        ])
        for record in core_archive:
            misses = ", ".join((record.get("score") or {}).get("missed_terms") or [])
            error = (record.get("error") or "").replace("|", "/")
            lines.append(
                f"| {record['id']} | {(record.get('score') or {}).get('outcome', 'failed')} | "
                f"{record.get('duration_ms', 0)/1000:.1f} | {record.get('attempt_count', 0)} / {record.get('retries', 0)} | "
                f"{(misses or error or '—')[:100]} |"
            )
        if heldout_archive:
            lines.extend([
                "",
                f"### Held-out Results Preserved ({label})",
                "",
                "| Case | Outcome | Expected verdict | Actual verdict | Verdict correct |",
                "| --- | --- | --- | --- | --- |",
            ])
            for record in heldout_archive:
                score = record.get("score") or {}
                lines.append(
                    f"| {record['id']} | {score.get('outcome', 'failed')} | "
                    f"{_record_expected_verdict(record) or '—'} | "
                    f"{score.get('review_status') or '—'} | "
                    f"{score.get('verdict_correct', False)} |"
                )

    lines.extend([
        "",
        "## Automated Test Suite (Non-LLM Checks)",
        "",
        "- Unit, integration, regression, API e2e, and scale tests live in `tests/` (`test_phase1.py`, `test_phase2.py`, `test_phase3.py`, `test_bugfixes.py`, `test_phase4.py`).",
        "- Scale test validates 100 docs + 500 CSV rows ingested with dedup, BM25 indexing, 25/25 recall, and query p95 latency.",
        "",
    ])
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate pipeline on data/test_cases.json with real LLM.")
    parser.add_argument("--call-pause", type=float, default=2.0, help="Seconds between LLM HTTP calls.")
    parser.add_argument("--case-pause", type=float, default=3.0, help="Seconds between test cases.")
    parser.add_argument("--max-retries", type=int, default=4, help="Max HTTP retries per LLM call.")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap on number of cases (0 = all).")
    parser.add_argument(
        "--heldout-cases",
        type=Path,
        help="Optional separate held-out case JSON; results are reported separately.",
    )
    parser.add_argument("--round-label", default="Round 1", help="Label used in EVALUATION.md.")
    parser.add_argument("--results-path", type=Path, default=BASE_DIR / "eval_results_round1.json")
    parser.add_argument(
        "--previous-results",
        type=Path,
        action="append",
        default=[],
        help="Earlier round JSON to preserve; may be supplied more than once.",
    )
    parser.add_argument("--p95-threshold-ms", type=float, default=60000.0)
    parser.add_argument("--resume", action="store_true", help="Resume from the selected results-path checkpoint.")
    parser.add_argument(
        "--case-id",
        action="append",
        default=[],
        help="Run only the named case ID; may be supplied more than once.",
    )
    args = parser.parse_args()

    base_settings = get_settings()
    if not base_settings.llm_base_url or not base_settings.llm_api_key or not base_settings.llm_model:
        parser.error("LLM configuration is incomplete; configure it without printing secret values.")

    cases: list[dict[str, Any]] = json.loads((BASE_DIR / "data" / "test_cases.json").read_text(encoding="utf-8"))
    if args.heldout_cases:
        heldout_cases = json.loads(args.heldout_cases.read_text(encoding="utf-8"))
        for case in heldout_cases:
            case["case_type"] = "heldout"
        existing_ids = {case["id"] for case in cases}
        heldout_ids = [case["id"] for case in heldout_cases]
        if len(set(heldout_ids)) != len(heldout_ids) or existing_ids.intersection(heldout_ids):
            parser.error("Held-out case IDs must be unique and distinct from the reviewed case set.")
        cases.extend(heldout_cases)
    if args.case_id:
        selected_ids = set(args.case_id)
        unknown_ids = selected_ids - {case["id"] for case in cases}
        if unknown_ids:
            parser.error(f"Unknown case ID(s): {', '.join(sorted(unknown_ids))}")
        cases = [case for case in cases if case["id"] in selected_ids]
    if args.limit > 0:
        cases = cases[: args.limit]

    eval_md = BASE_DIR / "EVALUATION.md"
    prior_rounds: list[tuple[str, list[dict[str, Any]]]] = []
    for previous_path in args.previous_results:
        if previous_path.exists():
            label = previous_path.stem.replace("eval_results_", "").replace("round", "Round ").title()
            prior_rounds.append(
                (label, json.loads(previous_path.read_text(encoding="utf-8")))
            )
    baseline_records = prior_rounds[-1][1] if prior_rounds else None

    records: list[dict[str, Any]] = []
    done_ids: set[str] = set()
    if args.resume and args.results_path.exists():
        records = json.loads(args.results_path.read_text(encoding="utf-8"))
        done_ids = {r["id"] for r in records}

    temp_dir = tempfile.TemporaryDirectory(prefix="bi-platform-eval-")
    settings = replace(
        base_settings,
        db_path=Path(temp_dir.name) / "eval_platform.db",
        max_retries=args.max_retries,
        retry_backoff=max(2.0, base_settings.retry_backoff),
    )
    store = Store(settings)
    store.ingest_sample_data(actor="eval_seed")
    llm = LLMClient(settings, min_interval_seconds=args.call_pause)
    pipeline = WorkflowPipeline(store=store, llm=llm, settings=settings)

    for i, case in enumerate(cases):
        if case["id"] in done_ids:
            print(f"[SKIP] {case['id']} already recorded")
            continue

        rl_before = llm.rate_limit_hits
        rt_before = llm.retry_count
        invalid_before = llm.validation_retry_count
        calls_before = llm.call_count
        t0 = time.perf_counter()
        print(f"[{i+1}/{len(cases)}] Running {case['id']}...", flush=True)
        run_id: str | None = None
        error: str | None = None
        actual_summary: str | None = None
        actual_insights: list[str] = []
        actual_findings: list[dict[str, Any]] = []
        actual_answerable: bool | None = None
        actual_review: dict[str, Any] = {}
        try:
            if case.get("case_type") == "validation":
                validation_store = Store(replace(
                    settings,
                    db_path=Path(temp_dir.name) / f"{case['id']}.db",
                ))
                ingestion = validation_store.ingest_csv(
                    f"{case['id']}.csv",
                    case["validation_csv"].encode("utf-8"),
                    actor="evaluate",
                )
                validation_result = {
                    **ingestion,
                    "records_total": validation_store.stats()["records"],
                }
                score = score_validation_case(case, validation_result)
                status = "validation_passed" if score["passed"] else "validation_failed"
                duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            else:
                if case.get("setup_document"):
                    uploaded = store.ingest_document(
                        f"{case['id']}.md",
                        case["setup_document"].encode("utf-8"),
                        actor="evaluate",
                    )
                    if uploaded["status"] != "ingested":
                        raise RuntimeError(f"Expected conflict fixture to ingest, got {uploaded['status']}")
                result = pipeline.run(case["question"], force=True, actor="evaluate")
                score = score_case(case, result)
                run_id = result["run_id"]
                status = result["status"]
                duration_ms = result["duration_ms"]
                findings = result.get("findings") or {}
                actual_summary = findings.get("summary")
                actual_insights = list(findings.get("insights") or [])
                actual_findings = list(findings.get("findings") or [])
                actual_answerable = findings.get("answerable")
                actual_review = result.get("review") or {}

            rec = {
                "id": case["id"],
                "category": case["category"],
                "case_type": case.get("case_type", "question"),
                "expected_answer": case["expected_answer"],
                "expect_answerable": case["expect_answerable"],
                "manual_baseline_seconds": case["manual_baseline_seconds"],
                "run_id": run_id,
                "status": status,
                "duration_ms": duration_ms,
                "attempt_count": llm.call_count - calls_before,
                "retries": llm.retry_count - rt_before,
                "invalid_output_retries": llm.validation_retry_count - invalid_before,
                "rate_limit_hits": llm.rate_limit_hits - rl_before,
                "score": score,
                "observed_summary": actual_summary,
                "observed_insights": actual_insights,
                "observed_findings": actual_findings,
                "actual_answerable": actual_answerable,
                "review_conflicts": actual_review.get("conflicts", []),
                "review_flags": actual_review.get("flags", []),
                "error": None,
            }
            print(
                f"  -> {score['outcome']} ({duration_ms/1000:.1f}s, "
                f"attempts={rec['attempt_count']}, retries={rec['retries']}, "
                f"429s={rec['rate_limit_hits']})",
                flush=True,
            )
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            rec = {
                "id": case["id"],
                "category": case["category"],
                "case_type": case.get("case_type", "question"),
                "expected_answer": case["expected_answer"],
                "expect_answerable": case["expect_answerable"],
                "manual_baseline_seconds": case["manual_baseline_seconds"],
                "run_id": run_id,
                "status": "failed",
                "duration_ms": duration_ms,
                "attempt_count": llm.call_count - calls_before,
                "retries": llm.retry_count - rt_before,
                "invalid_output_retries": llm.validation_retry_count - invalid_before,
                "rate_limit_hits": llm.rate_limit_hits - rl_before,
                "score": {"passed": False, "outcome": "failed", "traceable": False},
                "observed_summary": actual_summary,
                "observed_insights": actual_insights,
                "observed_findings": actual_findings,
                "actual_answerable": actual_answerable,
                "review_conflicts": actual_review.get("conflicts", []),
                "review_flags": actual_review.get("flags", []),
                "error": f"{type(exc).__name__}: {exc}",
            }
            print(f"  -> FAILED ({duration_ms/1000:.1f}s): {rec['error']}", flush=True)

        records.append(rec)
        args.results_path.parent.mkdir(parents=True, exist_ok=True)
        args.results_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
        write_evaluation_md(
            records,
            eval_md,
            args.call_pause,
            args.case_pause,
            baseline_records=baseline_records,
            round_label=args.round_label,
            p95_threshold_ms=args.p95_threshold_ms,
            prior_rounds=prior_rounds,
        )
        if "Repeated HTTP 429 responses" in str(error or rec.get("error") or ""):
            print("[PARTIAL] Repeated HTTP 429 responses; stopping without further retries.", flush=True)
            break

        if i < len(cases) - 1 and args.case_pause > 0:
            time.sleep(args.case_pause)

    passed = sum(1 for r in records if r["score"]["passed"])
    completed = sum(1 for r in records if r["status"] in {"awaiting_approval", "validation_passed"})
    print(f"DONE: {completed}/{len(records)} completed, {passed}/{completed or 1} passed. Wrote {eval_md.name}.")
    temp_dir.cleanup()


if __name__ == "__main__":
    main()
