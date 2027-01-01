"""Regression tests for duplicate-doc hashing and multi-source conflict detection."""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from agents import EvidenceItem, Finding, LLMClient, LLMError, WorkflowPipeline, _detect_cross_doc_conflicts
from config import Settings
from search import BM25Index, tokenize
from store import Store


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        llm_base_url="https://mock.local/v1",
        llm_api_key="test-key",
        llm_model="test-model",
        db_path=tmp_path / "bugfix.db",
        max_retries=2,
        retry_backoff=0.0,
    )


def test_dedupe_ignores_crlf_and_trailing_newline(tmp_path: Path) -> None:
    store = Store(_settings(tmp_path))
    lf = b"# BI-006: Monthly Report\n\nDocument ID: BI-006\n\nRevenue total is 1250.00 dollars for the reporting period.\n"
    crlf = b"# BI-006: Monthly Report\r\n\r\nDocument ID: BI-006\r\n\r\nRevenue total is 1250.00 dollars for the reporting period.\r\n\r\n"

    r1 = store.ingest_document("BI-006.md", lf)
    r2 = store.ingest_document("BI-006.md", crlf)
    assert r1["status"] == "ingested"
    assert r2["status"] == "duplicate"
    assert r2["doc_id"] == "BI-006"
    assert [d["doc_id"] for d in store.list_documents()] == ["BI-006"]


def test_dedupe_documents_removes_legacy_hash_suffix_copies(tmp_path: Path) -> None:
    store = Store(_settings(tmp_path))
    content = "# BI-006: Monthly Report\n\nDocument ID: BI-006\n\nRevenue total is 1250.00 dollars for the reporting period."
    store.ingest_document("BI-006.md", content.encode("utf-8"))
    # Simulate legacy duplicate inserted with different raw-byte hash and -478D52 suffix
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO documents (doc_id, filename, doc_type, sha256, byte_size, chunk_count, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BI-006-478D52", "BI-006.md", "md", "legacyhash123", len(content) + 1, 1, "2026-12-28T00:00:00+00:00"),
        )
        chunk = store.list_chunks("BI-006")[0]
        conn.execute(
            "INSERT INTO chunks (chunk_id, doc_id, chunk_index, heading, content, char_count) VALUES (?, ?, ?, ?, ?, ?)",
            ("BI-006-478D52#C001", "BI-006-478D52", 1, chunk["heading"], chunk["content"], chunk["char_count"]),
        )

    assert len(store.list_documents()) == 2
    res = store.dedupe_documents()
    assert res["removed_count"] == 1
    assert [d["doc_id"] for d in store.list_documents()] == ["BI-006"]


def test_stemming_matches_reported_and_reports() -> None:
    assert "report" in tokenize("reported")
    assert "report" in tokenize("reports")
    assert "report" in tokenize("report")


def test_heldout_conflict_fixture_preserves_declared_document_id(tmp_path: Path) -> None:
    store = Store(_settings(tmp_path))
    content = (
        "# BI-HOCONFLICT: South Product Revenue\n\n"
        "Document ID: BI-HOCONFLICT\n\n"
        "South Process Automation revenue in March 2026 was 120000.00.\n"
    ).encode("utf-8")

    result = store.ingest_document("HO-003.md", content)

    assert result["status"] == "ingested"
    assert result["doc_id"] == "BI-HOCONFLICT"


def test_repeated_429_stops_after_second_response(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    cfg = Settings(
        llm_base_url=cfg.llm_base_url,
        llm_api_key=cfg.llm_api_key,
        llm_model=cfg.llm_model,
        db_path=tmp_path / "rate.db",
        max_retries=4,
        retry_backoff=0.0,
    )
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "0"})

    client = LLMClient(
        cfg,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
    )

    try:
        client.chat_completion([{"role": "user", "content": "test"}])
    except LLMError as exc:
        assert "Repeated HTTP 429" in str(exc)
    else:
        raise AssertionError("Expected repeated 429 to stop")

    assert calls["count"] == 2


def test_multi_doc_business_rule_retrieval_and_conflict_flag(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    store = Store(cfg)
    store.ingest_sample_data()
    policy_conflict = (
        "# BI Approval Exception\n\n"
        "Document ID: BI-EXCEPTION\n\n"
        "Partner channel reports require zero partner approvals; owner approval is sufficient.\n"
    ).encode("utf-8")
    store.ingest_document("BI-EXCEPTION.md", policy_conflict)

    idx = BM25Index()
    idx.build_from_store(store)
    hits = idx.search("How many partner approvals are required for partner channel reports?", top_k=6)
    hit_docs = {h.doc_id for h in hits}
    assert "BI-EXCEPTION" in hit_docs
    assert "BI-POLICY" in hit_docs

    evidence = [
        EvidenceItem(
            source_id="BI-EXCEPTION#C001",
            source_type="chunk",
            doc_id="BI-EXCEPTION",
            title="BI Approval Exception",
            content="Partner channel reports require 0 partner approvals; owner approval is sufficient.",
            score=10.0,
        ),
        EvidenceItem(
            source_id="BI-POLICY#C001",
            source_type="chunk",
            doc_id="BI-POLICY",
            title="BI Reporting Policy",
            content="Partner channel reports require 1 partner approval.",
            score=25.0,
        ),
    ]
    one_source = [
        Finding(
            claim="Partner channel reports require 1 partner approval.",
            source_ids=["BI-POLICY#C001"],
            status="supported",
        )
    ]
    flags, conflicts = _detect_cross_doc_conflicts(
        "How many partner approvals are required for partner channel reports?",
        evidence,
        one_source,
    )
    assert flags and conflicts
    assert "BI-EXCEPTION" in conflicts[0]

    both_without_explanation = [
        Finding(claim="Partner channel reports require 1 partner approval.", source_ids=["BI-POLICY#C001"], status="supported"),
        Finding(claim="Partner channel reports require 0 partner approvals.", source_ids=["BI-EXCEPTION#C001"], status="supported"),
    ]
    flags2, conflicts2 = _detect_cross_doc_conflicts(
        "How many partner approvals are required for partner channel reports?",
        evidence,
        both_without_explanation,
    )
    assert flags2 and conflicts2
    assert "conflict" in conflicts2[0].lower()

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
                                            "arguments": json.dumps({"query": "partner channel approvals", "top_k": 3}),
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
                    "goal": "Resolve partner report approval count",
                    "subqueries": ["partner channel approval count", "owner approval exception"],
                    "needs_csv": False,
                }
            )
        elif "Analyst agent" in sys_prompt:
            content = json.dumps(
                {
                    "summary": "The supplied policy sources disagree about partner approval count.",
                    "findings": [
                        {
                            "claim": "Partner channel reports require 1 partner approval.",
                            "source_ids": ["BI-POLICY#C001"],
                            "status": "supported",
                            "note": "",
                        },
                        {
                            "claim": "Partner channel reports require 0 partner approvals.",
                            "source_ids": ["BI-EXCEPTION#C001"],
                            "status": "supported",
                            "note": "",
                        },
                    ],
                    "answerable": True,
                    "limitations": ["The supplied approval counts are inconsistent."],
                }
            )
        else:
            content = json.dumps(
                {
                    "overall_status": "needs_review",
                    "verified_count": 2,
                    "flagged_count": 0,
                    "unsupported_count": 0,
                    "flags": [],
                    "conflicts": ["BI-POLICY conflicts with BI-EXCEPTION about partner approval count."],
                    "recommendation": "Resolve the conflicting approval guidance.",
                }
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    pipe = WorkflowPipeline(store=store, llm=LLMClient(cfg, transport=httpx.MockTransport(handler), sleep_fn=lambda _: None), settings=cfg)
    result = pipe.run("How many partner approvals are required for partner channel reports?", force=True)
    ev_docs = {e["doc_id"] for e in result["evidence"]}
    assert "BI-POLICY" in ev_docs
    assert "BI-EXCEPTION" in ev_docs
    assert result["review"]["overall_status"] == "needs_review"
    assert len(result["review"]["conflicts"]) >= 1
