"""Phase 1 tests: config, sample ingestion, validation, dedup, search and deterministic metrics."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import Settings
from search import BM25Index, tokenize
from store import Store, ValidationError, chunk_text
from metric_tools import MetricValidationError, average_metric, calculate_group_totals, calculate_margin, sum_metric


def _make_store(tmp_path: Path) -> Store:
    settings = Settings(db_path=tmp_path / "test.db")
    return Store(settings)


def test_chunk_text_overlap_and_ids() -> None:
    body = "# Heading One\n" + ("word " * 220)
    chunks = chunk_text("DOC-999", body, chunk_size=300, chunk_overlap=50)
    assert len(chunks) >= 3
    assert chunks[0]["chunk_id"] == "DOC-999#C001"
    assert chunks[1]["chunk_id"] == "DOC-999#C002"
    assert all(c["heading"] == "Heading One" for c in chunks)


def test_chunk_text_rejects_empty() -> None:
    with pytest.raises(ValidationError):
        chunk_text("DOC-000", "   \n\n  ")


def test_ingest_sample_data_and_dedup(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    first = store.ingest_sample_data()
    assert len(first["documents"]) >= 1
    assert first["csv"]["inserted"] == 20
    assert first["csv"]["invalid_rows"] == []

    stats_1 = store.stats()
    assert stats_1["documents"] == 2
    assert stats_1["records"] == 20
    assert stats_1["chunks"] >= 1

    # Second run must produce zero duplicates
    second = store.ingest_sample_data()
    assert all(d["status"] == "duplicate" for d in second["documents"])
    assert second["csv"]["inserted"] == 0
    assert second["csv"]["duplicates"] == 20
    assert store.stats()["documents"] == 2
    assert store.stats()["records"] == 20
    assert store.stats()["chunks"] == stats_1["chunks"]


def test_upload_validation_rejects_invalid_inputs(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    with pytest.raises(ValidationError):
        store.ingest_document("malware.exe", b"abc")
    with pytest.raises(ValidationError):
        store.ingest_document("empty.md", b"")
    with pytest.raises(ValidationError):
        store.ingest_document("bad.txt", b"\xff\xfe\x00\x01")
    with pytest.raises(ValidationError):
        store.ingest_csv("bad.csv", b"col_a,col_b\n1,2\n")


def test_csv_partial_invalid_rows(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    data = (
        "record_id,region,product,channel,period,revenue,units,cost,owner,updated_at\n"
        "REC-100,North,Analytics,Direct,2026-03,1000.00,10,700.00,Team A,2026-04-01\n"
        "REC-101,,Analytics,Direct,2026-03,900.00,9,600.00,Team A,2026-04-01\n"
    ).encode("utf-8")
    res = store.ingest_csv("partial.csv", data)
    assert res["inserted"] == 1
    assert len(res["invalid_rows"]) == 1
    assert store.stats()["records"] == 1


def test_bm25_search_retrieval_recall(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.ingest_sample_data()
    idx = BM25Index()
    indexed = idx.build_from_store(store)
    assert indexed == store.stats()["chunks"] + store.stats()["records"]

    cases_path = Path(__file__).resolve().parent.parent / "data" / "test_cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    answerable = [
        c for c in cases
        if c["expect_answerable"] and c.get("case_type", "question") == "question"
    ]
    assert len(answerable) >= 15

    hit_docs = 0
    for case in answerable:
        hits = idx.search(case["question"], top_k=6)
        found_ids = {h.source_id for h in hits} | {h.doc_id for h in hits}
        if any(exp in found_ids for exp in case["expected_sources"]):
            hit_docs += 1

    # Baseline retrieval hit-rate across all 15 answerable reference cases
    assert hit_docs >= 14, f"Expected >=14/15 retrieval hits, got {hit_docs}/15"


def test_tokenize_preserves_technical_ids() -> None:
    toks = tokenize("What was North region revenue for Analytics Platform in 2026-03?")
    assert "2026-03" in toks
    assert "analytics" in toks
    assert "north" in toks


def test_audit_logs_recorded(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.ingest_document("DOC-500_note.md", b"# Note\nThis is a valid technical document with enough length.")
    logs = store.get_audit_logs(limit=10)
    assert len(logs) == 1
    assert logs[0]["event_type"] == "document_upload"
    assert logs[0]["status"] == "ok"


def test_deterministic_metric_tools() -> None:
    rows = [
        {"region": "North", "revenue": "125.50", "cost": "75.25"},
        {"region": "North", "revenue": "74.50", "cost": "24.75"},
        {"region": "South", "revenue": "100.00", "cost": "60.00"},
    ]
    assert sum_metric(rows, "revenue")["value"] == "300.00"
    assert average_metric(rows, "revenue")["value"] == "100.00"
    assert calculate_group_totals(rows, "region", "revenue")["groups"] == [
        {"group": "North", "value": "200.00", "row_count": 2},
        {"group": "South", "value": "100.00", "row_count": 1},
    ]
    assert calculate_margin(rows)["value"] == "46.67"


def test_metric_tools_reject_empty_and_invalid() -> None:
    with pytest.raises(MetricValidationError):
        average_metric([], "revenue")
    with pytest.raises(MetricValidationError):
        sum_metric([{"revenue": "NaN"}], "revenue")
    with pytest.raises(MetricValidationError):
        calculate_margin([{"revenue": "0", "cost": "10"}])

