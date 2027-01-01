"""SQLite persistence, validation, deduplication, chunking, and audit logging."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import Settings, get_settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    byte_size INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    FOREIGN KEY (doc_id) REFERENCES documents(doc_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    region TEXT NOT NULL,
    product TEXT NOT NULL,
    channel TEXT NOT NULL,
    period TEXT NOT NULL,
    revenue TEXT NOT NULL,
    units TEXT NOT NULL,
    cost TEXT NOT NULL,
    owner TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_hash TEXT NOT NULL UNIQUE,
    source_file TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    question TEXT NOT NULL,
    instructions TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    plan_json TEXT,
    evidence_json TEXT,
    metric_results_json TEXT,
    findings_json TEXT,
    review_json TEXT,
    error_message TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    duration_ms REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    decision TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('approved', 'rejected')),
    reviewer TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    run_id TEXT,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_runs_request_hash ON runs(request_hash);
CREATE INDEX IF NOT EXISTS idx_audit_run_id ON audit_logs(run_id);
"""


class ValidationError(ValueError):
    """Raised when uploaded files or structured inputs violate workflow rules."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_text(text: str) -> str:
    """Normalize line endings and trailing whitespace for stable content hashing."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extract_doc_id(filename: str, text: str) -> str:
    match = re.search(r"Document ID:\s*([A-Z0-9]+-[A-Z0-9]+)", text)
    if match:
        return match.group(1)
    stem_match = re.match(r"([A-Z0-9]+-[A-Z0-9]+)", Path(filename).stem.upper())
    if stem_match:
        return stem_match.group(1)
    slug = re.sub(r"[^A-Z0-9]+", "-", Path(filename).stem.upper()).strip("-")[:24]
    return f"DOC-{slug or uuid.uuid4().hex[:8].upper()}"


def chunk_text(
    doc_id: str,
    text: str,
    chunk_size: int = 600,
    chunk_overlap: int = 100,
    min_chunk_chars: int = 40,
) -> list[dict[str, Any]]:
    """Split text into overlapping heading-aware chunks with stable IDs."""
    if chunk_size <= 0:
        raise ValidationError("chunk_size must be positive")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValidationError("chunk_overlap must be >= 0 and < chunk_size")

    cleaned = text.replace("\r\n", "\n").strip()
    if not cleaned:
        raise ValidationError("Document content is empty after trimming whitespace")

    sections: list[tuple[str, str]] = []
    current_heading = ""
    buf: list[str] = []
    for line in cleaned.split("\n"):
        if line.startswith("#"):
            if buf:
                body = "\n".join(buf).strip()
                if body:
                    sections.append((current_heading, body))
                buf = []
            current_heading = line.lstrip("#").strip()
        else:
            buf.append(line)
    if buf:
        body = "\n".join(buf).strip()
        if body:
            sections.append((current_heading, body))

    if not sections:
        sections = [("", cleaned)]

    chunks: list[dict[str, Any]] = []
    step = chunk_size - chunk_overlap
    idx = 0

    for heading, body in sections:
        if len(body) <= chunk_size:
            pieces = [body]
        else:
            pieces = []
            start = 0
            while start < len(body):
                end = min(start + chunk_size, len(body))
                if end < len(body):
                    split_at = body.rfind("\n", start + step // 2, end)
                    if split_at == -1:
                        split_at = body.rfind(" ", start + step // 2, end)
                    if split_at != -1:
                        end = split_at
                piece = body[start:end].strip()
                if piece:
                    pieces.append(piece)
                if end >= len(body):
                    break
                start = max(end - chunk_overlap, start + 1)

        for piece in pieces:
            full_text = f"{heading}\n{piece}" if heading else piece
            if len(full_text) < min_chunk_chars and chunks:
                chunks[-1]["content"] = f"{chunks[-1]['content']}\n{full_text}"
                chunks[-1]["char_count"] = len(chunks[-1]["content"])
                continue
            idx += 1
            chunks.append(
                {
                    "chunk_id": f"{doc_id}#C{idx:03d}",
                    "doc_id": doc_id,
                    "chunk_index": idx,
                    "heading": heading,
                    "content": full_text,
                    "char_count": len(full_text),
                }
            )
    return chunks


class Store:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.db_path = Path(self.settings.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "metric_results_json" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN metric_results_json TEXT")

    def log_audit(
        self,
        event_type: str,
        status: str,
        message: str,
        actor: str = "system",
        run_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (event_type, actor, run_id, status, message, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (event_type, actor, run_id, status, message, json.dumps(metadata or {}), utc_now()),
            )

    def get_audit_logs(self, limit: int = 100, run_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def _validate_upload(self, filename: str, data: bytes) -> str:
        rules = self.settings.rules.get("upload", {})
        allowed = set(rules.get("allowed_extensions", [".md", ".txt", ".csv"]))
        max_bytes = int(rules.get("max_file_bytes", 5 * 1024 * 1024))
        ext = Path(filename).suffix.lower()
        if ext not in allowed:
            raise ValidationError(f"Unsupported file type '{ext}'. Allowed: {sorted(allowed)}")
        if not data:
            raise ValidationError(f"File '{filename}' is empty")
        if len(data) > max_bytes:
            raise ValidationError(f"File '{filename}' exceeds max size of {max_bytes} bytes")
        return ext

    def ingest_document(self, filename: str, data: bytes, actor: str = "user") -> dict[str, Any]:
        ext = self._validate_upload(filename, data)
        if ext == ".csv":
            return self.ingest_csv(filename, data, actor=actor)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"File '{filename}' must be valid UTF-8 text") from exc

        content_hash = sha256_text(normalize_text(text))
        dup_result: dict[str, Any] | None = None
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT doc_id, filename, chunk_count FROM documents WHERE sha256 = ?",
                (content_hash,),
            ).fetchone()
            if existing:
                dup_result = {
                    "status": "duplicate",
                    "doc_id": existing["doc_id"],
                    "filename": existing["filename"],
                    "chunk_count": existing["chunk_count"],
                }
        if dup_result:
            self.log_audit(
                "document_upload",
                "duplicate",
                f"Skipped duplicate document '{filename}' (matches {dup_result['doc_id']})",
                actor=actor,
                metadata={"filename": filename, "doc_id": dup_result["doc_id"], "sha256": content_hash},
            )
            return dup_result

        chunk_rules = self.settings.rules.get("chunking", {})
        doc_id = _extract_doc_id(filename, text)
        legacy_dup_result: dict[str, Any] | None = None
        with self.connect() as conn:
            same_id_row = conn.execute(
                "SELECT doc_id, filename, chunk_count FROM documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            if same_id_row:
                # Guard against legacy raw-byte hash mismatch on identical content
                existing_chunks = conn.execute(
                    "SELECT content FROM chunks WHERE doc_id = ? ORDER BY chunk_index",
                    (doc_id,),
                ).fetchall()
                existing_fp = sha256_text(normalize_text("\n".join(r["content"] for r in existing_chunks)))
                new_chunks_preview = chunk_text(
                    doc_id=doc_id,
                    text=text,
                    chunk_size=int(chunk_rules.get("chunk_size_chars", self.settings.chunk_size)),
                    chunk_overlap=int(chunk_rules.get("chunk_overlap_chars", self.settings.chunk_overlap)),
                    min_chunk_chars=int(chunk_rules.get("min_chunk_chars", 40)),
                )
                new_fp = sha256_text(normalize_text("\n".join(c["content"] for c in new_chunks_preview)))
                if existing_fp == new_fp:
                    conn.execute("UPDATE documents SET sha256 = ? WHERE doc_id = ?", (content_hash, doc_id))
                    legacy_dup_result = {
                        "status": "duplicate",
                        "doc_id": same_id_row["doc_id"],
                        "filename": same_id_row["filename"],
                        "chunk_count": same_id_row["chunk_count"],
                    }
                else:
                    doc_id = f"{doc_id}-{content_hash[:6].upper()}"
        if legacy_dup_result:
            self.log_audit(
                "document_upload",
                "duplicate",
                f"Skipped duplicate document '{filename}' (normalized content matches {legacy_dup_result['doc_id']})",
                actor=actor,
                metadata={"filename": filename, "doc_id": legacy_dup_result["doc_id"], "sha256": content_hash},
            )
            return legacy_dup_result

        chunks = chunk_text(
            doc_id=doc_id,
            text=text,
            chunk_size=int(chunk_rules.get("chunk_size_chars", self.settings.chunk_size)),
            chunk_overlap=int(chunk_rules.get("chunk_overlap_chars", self.settings.chunk_overlap)),
            min_chunk_chars=int(chunk_rules.get("min_chunk_chars", 40)),
        )

        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO documents (doc_id, filename, doc_type, sha256, byte_size, chunk_count, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (doc_id, filename, ext.lstrip("."), content_hash, len(data), len(chunks), utc_now()),
            )
            conn.executemany(
                """
                INSERT INTO chunks (chunk_id, doc_id, chunk_index, heading, content, char_count)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (c["chunk_id"], c["doc_id"], c["chunk_index"], c["heading"], c["content"], c["char_count"])
                    for c in chunks
                ],
            )

        self.log_audit(
            "document_upload",
            "ok",
            f"Ingested document {doc_id} ({len(chunks)} chunks) from '{filename}'",
            actor=actor,
            metadata={"doc_id": doc_id, "filename": filename, "chunks": len(chunks)},
        )
        return {"status": "ingested", "doc_id": doc_id, "filename": filename, "chunk_count": len(chunks)}

    def ingest_csv(self, filename: str, data: bytes, actor: str = "user") -> dict[str, Any]:
        self._validate_upload(filename, data)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"CSV '{filename}' must be valid UTF-8") from exc

        reader = csv.DictReader(io.StringIO(text))
        required = self.settings.rules.get("upload", {}).get(
            "required_csv_columns",
            ["record_id", "region", "product", "channel", "period", "revenue", "units", "cost", "owner", "updated_at"],
        )
        if not reader.fieldnames:
            raise ValidationError(f"CSV '{filename}' is missing a header row")
        missing = [col for col in required if col not in reader.fieldnames]
        if missing:
            raise ValidationError(f"CSV '{filename}' missing required columns: {missing}")

        inserted = 0
        duplicates = 0
        invalid_rows: list[str] = []
        now = utc_now()

        with self.connect() as conn:
            for row_num, row in enumerate(reader, start=2):
                cleaned = {col: (row.get(col) or "").strip() for col in required}
                if any(not cleaned[col] for col in required):
                    invalid_rows.append(f"Row {row_num}: empty required field(s)")
                    continue
                for col in ("revenue", "units", "cost"):
                    try:
                        value = float(cleaned[col])
                        if value < 0 or not math.isfinite(value):
                            raise ValueError
                    except ValueError:
                        invalid_rows.append(f"Row {row_num}: invalid {col} value")
                        break
                else:
                    if not re.fullmatch(r"\d{4}-\d{2}", cleaned["period"]):
                        invalid_rows.append(f"Row {row_num}: period must use YYYY-MM")
                        continue
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned["updated_at"]):
                        invalid_rows.append(f"Row {row_num}: updated_at must use YYYY-MM-DD")
                        continue
                    row_hash = sha256_text(json.dumps(cleaned, sort_keys=True))
                    exists = conn.execute(
                        "SELECT 1 FROM records WHERE record_id = ? OR row_hash = ?",
                        (cleaned["record_id"], row_hash),
                    ).fetchone()
                    if exists:
                        duplicates += 1
                        continue
                    conn.execute(
                        """
                        INSERT INTO records
                            (record_id, region, product, channel, period, revenue, units, cost, owner, updated_at, row_hash, source_file, ingested_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cleaned["record_id"], cleaned["region"], cleaned["product"], cleaned["channel"],
                            cleaned["period"], cleaned["revenue"], cleaned["units"], cleaned["cost"],
                            cleaned["owner"], cleaned["updated_at"], row_hash, filename, now,
                        ),
                    )
                    inserted += 1
                continue

        self.log_audit(
            "csv_upload",
            "ok" if not invalid_rows else "partial",
            f"Ingested CSV '{filename}': {inserted} inserted, {duplicates} duplicates, {len(invalid_rows)} invalid",
            actor=actor,
            metadata={"filename": filename, "inserted": inserted, "duplicates": duplicates, "invalid": invalid_rows[:10]},
        )
        return {
            "status": "ingested" if inserted else ("duplicate" if duplicates and not invalid_rows else "invalid"),
            "filename": filename,
            "inserted": inserted,
            "duplicates": duplicates,
            "invalid_rows": invalid_rows,
        }

    def ingest_sample_data(self, data_dir: Path | None = None, actor: str = "system") -> dict[str, Any]:
        root = data_dir or (Path(__file__).resolve().parent / "data")
        docs_dir = root / "docs"
        results: dict[str, Any] = {"documents": [], "csv": None}
        if docs_dir.exists():
            for path in sorted(docs_dir.iterdir()):
                if path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                    results["documents"].append(self.ingest_document(path.name, path.read_bytes(), actor=actor))
        ref_path = root / "reference_material.md"
        if ref_path.exists():
            results["documents"].append(self.ingest_document(ref_path.name, ref_path.read_bytes(), actor=actor))
        csv_path = root / "records.csv"
        if csv_path.exists():
            results["csv"] = self.ingest_csv(csv_path.name, csv_path.read_bytes(), actor=actor)
        return results

    def list_documents(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM documents ORDER BY doc_id").fetchall()
        return [dict(r) for r in rows]

    def list_chunks(self, doc_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if doc_id:
                rows = conn.execute(
                    "SELECT * FROM chunks WHERE doc_id = ? ORDER BY chunk_index",
                    (doc_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM chunks ORDER BY doc_id, chunk_index").fetchall()
        return [dict(r) for r in rows]

    def list_records(self, region: str | None = None, service: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if region:
                rows = conn.execute(
                    "SELECT * FROM records WHERE region = ? ORDER BY record_id",
                    (region,),
                ).fetchall()
            elif service:
                rows = conn.execute(
                    "SELECT * FROM records WHERE product = ? ORDER BY record_id",
                    (service,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM records ORDER BY record_id").fetchall()
        return [dict(r) for r in rows]

    def corpus_signature(self) -> str:
        with self.connect() as conn:
            doc_hashes = [r[0] for r in conn.execute("SELECT sha256 FROM documents ORDER BY doc_id").fetchall()]
            rec_hashes = [r[0] for r in conn.execute("SELECT row_hash FROM records ORDER BY record_id").fetchall()]
        return sha256_text("|".join(doc_hashes) + "||" + "|".join(rec_hashes))

    def find_run_by_request_hash(self, request_hash: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM runs
                WHERE request_hash = ?
                  AND status IN ('running', 'awaiting_approval', 'approved', 'rejected', 'completed', 'failed', 'interrupted')
                ORDER BY created_at DESC LIMIT 1
                """,
                (request_hash,),
            ).fetchone()
        return dict(row) if row else None

    def create_run(self, run_id: str, request_hash: str, question: str, instructions: str = "") -> dict[str, Any]:
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, request_hash, question, instructions, status, attempt_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', 0, ?, ?)
                """,
                (run_id, request_hash, question, instructions, now, now),
            )
        return self.get_run(run_id) or {}

    def update_run(self, run_id: str, **fields: Any) -> None:
        allowed = {
            "status", "plan_json", "evidence_json", "metric_results_json", "findings_json", "review_json",
            "error_message", "attempt_count", "duration_ms",
        }
        updates: dict[str, Any] = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = utc_now()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        values = list(updates.values()) + [run_id]
        with self.connect() as conn:
            conn.execute(f"UPDATE runs SET {set_clause} WHERE run_id = ?", values)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def record_agent_decision(
        self,
        run_id: str,
        agent_name: str,
        decision: str,
        details: dict[str, Any],
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_decisions (run_id, agent_name, decision, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, agent_name, decision, json.dumps(details), utc_now()),
            )

    def get_agent_decisions(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_decisions WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_approval(
        self,
        run_id: str,
        decision: str,
        reviewer: str,
        comment: str = "",
    ) -> dict[str, Any]:
        if decision not in {"approved", "rejected"}:
            raise ValidationError("Approval decision must be 'approved' or 'rejected'")
        if not reviewer.strip():
            raise ValidationError("Reviewer name is required")
        run = self.get_run(run_id)
        if not run:
            raise ValidationError(f"Run '{run_id}' not found")
        if run["status"] not in {"awaiting_approval", "approved", "rejected"}:
            raise ValidationError(f"Run '{run_id}' in status '{run['status']}' cannot be reviewed")

        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals (run_id, decision, reviewer, comment, decided_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, decision, reviewer.strip(), comment.strip(), now),
            )
            conn.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (decision, now, run_id),
            )
        self.log_audit(
            "human_review",
            decision,
            f"Run {run_id} {decision} by {reviewer.strip()}",
            actor=reviewer.strip(),
            run_id=run_id,
            metadata={"comment": comment.strip()},
        )
        return {"run_id": run_id, "decision": decision, "reviewer": reviewer.strip(), "decided_at": now}

    def recover_interrupted_runs(self, actor: str = "system") -> list[str]:
        """Mark active runs interrupted so their persisted checkpoints can be resumed."""
        msg = "Interrupted before completion; resume this run to continue from its last checkpoint."
        now = utc_now()
        recovered: list[str] = []
        with self.connect() as conn:
            rows = conn.execute("SELECT run_id FROM runs WHERE status = 'running'").fetchall()
            recovered = [r["run_id"] for r in rows]
            if recovered:
                conn.executemany(
                    "UPDATE runs SET status = 'interrupted', error_message = ?, updated_at = ? WHERE run_id = ?",
                    [(msg, now, rid) for rid in recovered],
                )
        for rid in recovered:
            self.log_audit("bi_run", "interrupted_recovered", msg, actor=actor, run_id=rid)
        return recovered

    def get_approvals(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY id DESC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def dedupe_documents(self, actor: str = "system") -> dict[str, Any]:
        """Remove duplicate documents sharing identical normalized chunk content."""
        suffix_re = re.compile(r"-[0-9A-F]{6}$")
        removed: list[dict[str, str]] = []
        with self.connect() as conn:
            docs = conn.execute(
                "SELECT doc_id, filename, sha256, uploaded_at FROM documents ORDER BY uploaded_at ASC, doc_id ASC"
            ).fetchall()
            groups: dict[str, list[sqlite3.Row]] = {}
            for doc in docs:
                chunks = conn.execute(
                    "SELECT content FROM chunks WHERE doc_id = ? ORDER BY chunk_index ASC",
                    (doc["doc_id"],),
                ).fetchall()
                fp = sha256_text(normalize_text("\n".join(c["content"] for c in chunks)))
                groups.setdefault(fp, []).append(doc)

            for fp, items in groups.items():
                if len(items) < 2:
                    continue
                # Prefer canonical ID without -XXXXXX suffix, then oldest uploaded_at
                items.sort(key=lambda d: (bool(suffix_re.search(d["doc_id"])), d["uploaded_at"], d["doc_id"]))
                keeper = items[0]
                for dup in items[1:]:
                    conn.execute("DELETE FROM documents WHERE doc_id = ?", (dup["doc_id"],))
                    removed.append({"removed_doc_id": dup["doc_id"], "kept_doc_id": keeper["doc_id"], "filename": dup["filename"]})

        if removed:
            self.log_audit(
                "dedupe_documents",
                "ok",
                f"Removed {len(removed)} duplicate document(s)",
                actor=actor,
                metadata={"removed": removed},
            )
        return {"removed_count": len(removed), "removed": removed}

    def stats(self) -> dict[str, int]:
        with self.connect() as conn:
            return {
                "documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
                "chunks": conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
                "records": conn.execute("SELECT COUNT(*) FROM records").fetchone()[0],
                "runs": conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "audit_logs": conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
            }

