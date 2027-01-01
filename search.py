"""Pure-Python Okapi BM25 search over document chunks and structured CSV records."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from store import Store

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "did", "do", "does",
    "for", "from", "has", "have", "how", "in", "is", "it", "its", "of",
    "on", "or", "should", "that", "the", "this", "to", "was", "were",
    "what", "when", "where", "which", "who", "why", "with",
}

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._:/%-]*")

MONTH_NUMBERS = {
    "january": "01", "february": "02", "march": "03",
}


def _light_stem(token: str) -> str | None:
    """Minimal deterministic English stemmer for technical terms (e.g. retried/retries -> retry)."""
    if len(token) <= 4 or any(ch.isdigit() for ch in token):
        return None
    if token.endswith("ied") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ing") and len(token) > 6:
        return token[:-3]
    if token.endswith("ed") and len(token) > 5:
        return token[:-2]
    if token.endswith("es") and len(token) > 5 and token[-3] in "sxzho":
        return token[:-2]
    if token.endswith("s") and not token.endswith("ss") and len(token) > 4:
        return token[:-1]
    return None


def tokenize(text: str) -> list[str]:
    """Lowercase tokenizer preserving technical identifiers, numbers, symbols, and light stems."""
    raw_tokens = TOKEN_RE.findall(text.lower())
    tokens: list[str] = []
    for tok in raw_tokens:
        cleaned = tok.strip(".,:;()[]\"'")
        if not cleaned or cleaned in STOPWORDS:
            continue
        tokens.append(cleaned)
        stem = _light_stem(cleaned)
        if stem and stem != cleaned and stem not in STOPWORDS:
            tokens.append(stem)
        if cleaned in MONTH_NUMBERS:
            match = re.search(r"\b(202\d)\b", text.lower())
            if match:
                tokens.append(f"{match.group(1)}-{MONTH_NUMBERS[cleaned]}")
        # Also split hyphen/underscore/slash compounds for broader recall
        if any(sep in cleaned for sep in ("-", "_", "/")):
            for part in re.split(r"[-_/]+", cleaned):
                if part and part not in STOPWORDS and part != cleaned:
                    tokens.append(part)
                    p_stem = _light_stem(part)
                    if p_stem and p_stem != part and p_stem not in STOPWORDS:
                        tokens.append(p_stem)
    return tokens


@dataclass
class SearchHit:
    source_id: str
    source_type: str  # "chunk" or "record"
    doc_id: str
    title: str
    content: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_type": self.source_type,
            "doc_id": self.doc_id,
            "title": self.title,
            "content": self.content,
            "score": round(self.score, 4),
        }


class BM25Index:
    """Okapi BM25 index (k1=1.5, b=0.75) over chunks and CSV records."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.docs: list[dict[str, Any]] = []
        self.doc_freqs: list[Counter[str]] = []
        self.doc_lens: list[int] = []
        self.df: Counter[str] = Counter()
        self.avg_dl: float = 0.0

    def build_from_store(self, store: Store) -> int:
        entries: list[dict[str, Any]] = []
        for chunk in store.list_chunks():
            entries.append(
                {
                    "source_id": chunk["chunk_id"],
                    "source_type": "chunk",
                    "doc_id": chunk["doc_id"],
                    "title": chunk["heading"] or chunk["doc_id"],
                    "content": chunk["content"],
                }
            )
        for rec in store.list_records():
            text = (
                f"{rec['record_id']} region {rec['region']} product {rec['product']} "
                f"channel {rec['channel']} period {rec['period']} revenue {rec['revenue']} "
                f"units {rec['units']} cost {rec['cost']} owner {rec['owner']} "
                f"updated {rec['updated_at']}"
            )
            entries.append(
                {
                    "source_id": rec["record_id"],
                    "source_type": "record",
                    "doc_id": rec["source_file"],
                    "title": f"{rec['region']} {rec['product']} {rec['period']}",
                    "content": text,
                }
            )
        self.index(entries)
        return len(entries)

    def index(self, entries: list[dict[str, Any]]) -> None:
        self.docs = entries
        self.doc_freqs = []
        self.doc_lens = []
        self.df = Counter()

        total_len = 0
        for entry in entries:
            toks = tokenize(f"{entry['source_id']} {entry['title']} {entry['content']}")
            tf = Counter(toks)
            self.doc_freqs.append(tf)
            self.doc_lens.append(len(toks))
            total_len += len(toks)
            for term in tf:
                self.df[term] += 1

        self.avg_dl = (total_len / len(entries)) if entries else 0.0

    def search(self, query: str, top_k: int = 6, min_score: float = 0.01) -> list[SearchHit]:
        if not self.docs or not query.strip():
            return []
        q_tokens = tokenize(query)
        if not q_tokens:
            return []

        n_docs = len(self.docs)
        scores: list[tuple[float, int]] = []
        for idx, tf in enumerate(self.doc_freqs):
            dl = self.doc_lens[idx]
            score = 0.0
            for term in q_tokens:
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                doc_freq = self.df[term]
                idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                denom = freq + self.k1 * (1.0 - self.b + self.b * (dl / self.avg_dl))
                score += idf * ((freq * (self.k1 + 1.0)) / denom)
            if score >= min_score:
                scores.append((score, idx))

        scores.sort(key=lambda item: item[0], reverse=True)
        hits: list[SearchHit] = []
        for score, idx in scores[:top_k]:
            d = self.docs[idx]
            hits.append(
                SearchHit(
                    source_id=d["source_id"],
                    source_type=d["source_type"],
                    doc_id=d["doc_id"],
                    title=d["title"],
                    content=d["content"],
                    score=score,
                )
            )
        return hits


def search_store(store: Store, query: str, top_k: int = 6, min_score: float = 0.01) -> list[SearchHit]:
    idx = BM25Index()
    idx.build_from_store(store)
    return idx.search(query, top_k=top_k, min_score=min_score)

