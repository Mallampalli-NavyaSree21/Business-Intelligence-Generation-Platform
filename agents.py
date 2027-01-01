"""OpenAI-compatible LLM client, validated schemas, and BI workflow pipeline."""
from __future__ import annotations

import calendar
import json
import logging
import re
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Literal, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError as PydanticValidationError

from config import Settings, get_settings
from metric_tools import (
    MetricValidationError,
    average_metric,
    calculate_group_totals,
    calculate_margin,
    calculate_period_change,
    sum_metric,
)
from search import BM25Index, tokenize
from store import Store, ValidationError, sha256_text

logger = logging.getLogger("bi_platform.agents")
T = TypeVar("T", bound=BaseModel)

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        secs = float(header_value.strip())
        return max(0.0, min(secs, 60.0))
    except ValueError:
        return None


class LLMError(RuntimeError):
    """Actionable LLM dependency error (never includes secret values)."""


class NoMetricEvidenceError(ValidationError):
    """A metric request cannot produce a supported result and must abstain."""


class NoMatchingRowsError(NoMetricEvidenceError):
    """A valid metric request selected no source rows."""


class NoMetricToolsRequestedError(NoMetricEvidenceError):
    """The model requested metrics but returned no usable calculations."""


# --- Validated Structured Output Schemas ---

class PlanOutput(BaseModel):
    goal: str = Field(min_length=3)
    subqueries: list[str] = Field(min_length=1, max_length=4)
    needs_csv: bool = False
    rationale: str = ""


class MetricToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: Literal[
        "sum_revenue",
        "sum_units",
        "sum_cost",
        "average_revenue",
        "average_units",
        "average_cost",
        "gross_margin_percent",
        "group_revenue",
        "group_units",
        "group_cost",
        "period_change_revenue",
    ]
    filters: dict[str, str] = Field(default_factory=dict)
    group_by: Literal["region", "product", "channel", "period"] | None = None


class ChartRequest(BaseModel):
    chart_type: Literal["bar", "line", "pie"] = "bar"
    title: str = Field(min_length=3)
    metric_id: str = Field(min_length=1)


class EvidenceItem(BaseModel):
    source_id: str
    source_type: Literal["chunk", "record", "metric"]
    doc_id: str
    title: str
    content: str
    score: float
    subquery: str = ""


class Finding(BaseModel):
    claim: str = Field(min_length=3)
    source_ids: list[str] = Field(default_factory=list)
    status: Literal["supported", "uncertain", "unsupported"] = "uncertain"
    note: str = ""
    metric_ids: list[str] = Field(default_factory=list)


class AnalystOutput(BaseModel):
    summary: str = Field(min_length=3)
    insights: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    charts: list[ChartRequest] = Field(default_factory=list)
    answerable: bool = True
    limitations: list[str] = Field(default_factory=list)


class ReviewFlag(BaseModel):
    claim_index: int = Field(ge=0)
    source_ids: list[str] = Field(default_factory=list)
    severity: Literal["warning", "error"] = "warning"
    reason: str = Field(min_length=3)


class ReviewOutput(BaseModel):
    overall_status: Literal["pass", "needs_review", "insufficient_evidence"]
    verified_count: int = Field(ge=0)
    flagged_count: int = Field(ge=0)
    unsupported_count: int = Field(ge=0)
    flags: list[ReviewFlag] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    recommendation: str = ""


BI_METRIC_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "calculate_bi_metric",
        "description": (
            "Compute a BI metric from validated source rows. Python computes all numbers; "
            "select a metric and filters, never provide a result value."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "enum": [
                        "sum_revenue", "sum_units", "sum_cost",
                        "average_revenue", "average_units", "average_cost",
                        "gross_margin_percent",
                        "group_revenue", "group_units", "group_cost",
                        "period_change_revenue",
                    ],
                },
                "filters": {
                    "type": "object",
                    "properties": {
                        "region": {"type": "string"},
                        "product": {"type": "string"},
                        "channel": {"type": "string"},
                        "period": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                "group_by": {
                    "type": "string",
                    "enum": ["region", "product", "channel", "period"],
                },
            },
            "required": ["metric"],
            "additionalProperties": False,
        },
    },
}


# --- Retriever Tool ---

RETRIEVE_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "retrieve_evidence",
        "description": "Search indexed technical document chunks and structured CSV records using BM25.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Focused technical search query."},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Max hits to return."},
            },
            "required": ["query"],
        },
    },
}


class RetrieverTool:
    """BM25 search tool callable by the retrieval agent step."""

    def __init__(self, store: Store, default_top_k: int = 6, min_score: float = 0.01) -> None:
        self.store = store
        self.default_top_k = default_top_k
        self.min_score = min_score
        self.index = BM25Index()
        self.indexed_count = self.index.build_from_store(store)

    def retrieve(self, query: str, top_k: int | None = None) -> list[EvidenceItem]:
        limit = max(1, min(int(top_k or self.default_top_k), 20))
        hits = self.index.search(query, top_k=limit, min_score=self.min_score)
        return [
            EvidenceItem(
                source_id=h.source_id,
                source_type=h.source_type,  # type: ignore[arg-type]
                doc_id=h.doc_id,
                title=h.title,
                content=h.content,
                score=round(h.score, 4),
                subquery=query,
            )
            for h in hits
        ]


# --- JSON Parsing Helper ---

def extract_json_object(text: str) -> dict[str, Any]:
    """Extract and parse the first JSON object from an LLM text response."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not match:
        raise LLMError("LLM response did not contain a JSON object")
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM returned malformed JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("Parsed JSON payload must be an object")
    return parsed


# --- OpenAI-Compatible LLM Client with Retry ---

class LLMClient:
    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        min_interval_seconds: float = 0.0,
    ) -> None:
        self.settings = settings or get_settings()
        self.transport = transport
        self.sleep_fn = sleep_fn
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._last_call_ts = 0.0
        self.call_count = 0
        self.retry_count = 0
        self.rate_limit_hits = 0
        self.validation_retry_count = 0
        self._consecutive_rate_limit_hits = 0

    def _pace(self) -> None:
        if self.min_interval_seconds <= 0.0 or self._last_call_ts == 0.0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        wait = self.min_interval_seconds - elapsed
        if wait > 0:
            self.sleep_fn(wait)

    def _validate_config(self) -> None:
        missing = []
        if not self.settings.llm_base_url:
            missing.append("LLM_BASE_URL")
        if not self.settings.llm_api_key:
            missing.append("LLM_API_KEY")
        if not self.settings.llm_model:
            missing.append("LLM_MODEL")
        if missing:
            raise LLMError(f"Missing required LLM configuration in .env: {', '.join(missing)}")

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float = 0.0,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        self._validate_config()
        url = f"{self.settings.llm_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.settings.llm_model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        max_retries = max(1, int(self.settings.max_retries))
        backoff = max(0.0, float(self.settings.retry_backoff))
        last_error: str = ""

        with httpx.Client(timeout=self.settings.request_timeout, transport=self.transport) as client:
            for attempt in range(1, max_retries + 1):
                self._pace()
                self._last_call_ts = time.monotonic()
                self.call_count += 1
                try:
                    resp = client.post(url, headers=headers, json=payload)
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                    last_error = f"Network error ({type(exc).__name__}): {exc}".replace(self.settings.llm_api_key, "[REDACTED]")
                    logger.warning("LLM network error attempt=%d/%d: %s", attempt, max_retries, last_error)
                    if attempt < max_retries:
                        self.retry_count += 1
                        wait = backoff * (2 ** (attempt - 1))
                        self.sleep_fn(wait)
                        continue
                    raise LLMError(f"LLM endpoint unreachable after {max_retries} attempts: {last_error}") from exc

                if resp.status_code in RETRYABLE_STATUS_CODES:
                    last_error = f"HTTP {resp.status_code}"
                    if resp.status_code == 429:
                        self.rate_limit_hits += 1
                        self._consecutive_rate_limit_hits += 1
                        if self._consecutive_rate_limit_hits >= 2:
                            raise LLMError(
                                f"Repeated HTTP 429 responses; stopping evaluation after "
                                f"{self._consecutive_rate_limit_hits} rate limits"
                            )
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                        wait = retry_after if retry_after is not None else max(5.0, backoff * (2 ** (attempt - 1)))
                        logger.warning("LLM rate limited (429) attempt=%d/%d; pausing %.1fs", attempt, max_retries, wait)
                    else:
                        wait = backoff * (2 ** (attempt - 1))
                        logger.warning("LLM transient %s attempt=%d/%d; retrying in %.1fs", last_error, attempt, max_retries, wait)
                    if attempt < max_retries:
                        self.retry_count += 1
                        self.sleep_fn(wait)
                        continue
                    raise LLMError(f"LLM returned {last_error} after {max_retries} attempts")

                if resp.status_code >= 400:
                    detail = resp.text[:200].replace(self.settings.llm_api_key, "[REDACTED]")
                    # Fallback if a provider rejects response_format json_object
                    if json_mode and resp.status_code == 400 and "response_format" in detail.lower():
                        if attempt == max_retries:
                            raise LLMError(
                                "LLM endpoint rejected JSON response mode and no fallback attempt remains"
                            )
                        self.retry_count += 1
                        logger.info("LLM endpoint rejected JSON response mode; retrying without it")
                        payload.pop("response_format", None)
                        json_mode = False
                        continue
                    logger.error("LLM non-retryable HTTP %d: %s", resp.status_code, detail)
                    raise LLMError(f"LLM request failed with HTTP {resp.status_code}: {detail}")

                try:
                    self._consecutive_rate_limit_hits = 0
                    return resp.json()
                except json.JSONDecodeError as exc:
                    raise LLMError(f"LLM returned non-JSON HTTP body: {exc}") from exc

        raise LLMError(f"LLM request failed: {last_error}")

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type[T],
        temperature: float = 0.0,
    ) -> T:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        last_err: Exception | None = None
        for attempt in range(2):
            data = self.chat_completion(messages, temperature=temperature, json_mode=True)
            choices = data.get("choices") or []
            if not choices:
                raise LLMError("LLM response missing 'choices'")
            content = (choices[0].get("message") or {}).get("content") or ""
            try:
                parsed = extract_json_object(content)
                return schema.model_validate(parsed)
            except (LLMError, PydanticValidationError) as exc:
                last_err = exc
                if attempt == 0:
                    self.retry_count += 1
                    self.validation_retry_count += 1
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"Output failed validation: {exc}. Return ONLY a valid JSON object matching the schema.",
                        }
                    )
                    continue
        raise LLMError(f"Structured output validation failed for {schema.__name__}: {last_err}")


# --- Deterministic Evidence Validation ---

def _numbers_supported_by_rows(rows: list[dict[str, Any]], text: str) -> set[str]:
    """Return source values and calculations independently reproducible from cited rows."""
    values: set[str] = set()

    def decimal_value(row: dict[str, Any], field: str) -> Decimal:
        try:
            value = Decimal(str(row[field]).strip())
        except (KeyError, InvalidOperation) as exc:
            raise MetricValidationError(f"Invalid numeric value for {field}") from exc
        if not value.is_finite():
            raise MetricValidationError(f"Invalid numeric value for {field}")
        return value

    def add(value: Decimal) -> None:
        if value.is_finite():
            values.update(_numbers_in_text(str(value)))

    for row in rows:
        for field in ("revenue", "units", "cost"):
            if row.get(field) is not None:
                values.update(_numbers_in_text(str(row[field])))

    if not rows:
        return values

    lower_text = text.casefold()
    requested_fields = [
        field for field, terms in {
            "revenue": ("revenue", "sales"),
            "units": ("unit",),
            "cost": ("cost",),
        }.items()
        if any(term in lower_text for term in terms)
    ]
    if not requested_fields:
        return values

    group_dimensions = ("region", "product", "channel", "period")
    dimension_values: dict[str, set[str]] = {}
    for dimension in group_dimensions:
        mentioned = {
            str(row[dimension])
            for row in rows
            if row.get(dimension)
            and str(row[dimension]).casefold() in lower_text
        }
        if mentioned:
            dimension_values[dimension] = mentioned

    candidate_row_sets = [(rows, False)]
    for dimension, mentioned_values in dimension_values.items():
        for value in mentioned_values:
            candidate_row_sets.append(
                (
                    [row for row in rows if str(row.get(dimension, "")).casefold() == value.casefold()],
                    True,
                )
            )
    if dimension_values:
        for region in dimension_values.get("region", {None}):
            for product in dimension_values.get("product", {None}):
                for channel in dimension_values.get("channel", {None}):
                    for period in dimension_values.get("period", {None}):
                        selected = [
                            row for row in rows
                            if (region is None or str(row.get("region", "")).casefold() == region.casefold())
                            and (product is None or str(row.get("product", "")).casefold() == product.casefold())
                            and (channel is None or str(row.get("channel", "")).casefold() == channel.casefold())
                            and (period is None or str(row.get("period", "")).casefold() == period.casefold())
                        ]
                        if selected:
                            candidate_row_sets.append((selected, True))

    wants_total = any(word in lower_text for word in ("total", "sum", "combined", "across"))
    wants_average = any(word in lower_text for word in ("average", "mean", "per record"))
    wants_change = any(word in lower_text for word in ("change", "increased", "decreased", "unchanged"))
    wants_margin = "margin" in lower_text

    for selected, is_group in candidate_row_sets:
        if not selected:
            continue
        if "record" in lower_text and any(word in lower_text for word in ("count", "records", "rows")):
            values.update(_numbers_in_text(str(len(selected))))
        for field in requested_fields:
            try:
                field_values = [decimal_value(row, field) for row in selected]
            except (KeyError, MetricValidationError):
                continue
            if wants_total or is_group or len(selected) == 1:
                add(sum(field_values, Decimal("0")))
            if wants_average:
                add(sum(field_values, Decimal("0")) / Decimal(len(field_values)))
            if wants_change and field == "revenue":
                period_totals: dict[str, Decimal] = {}
                for row, value in zip(selected, field_values):
                    period = str(row.get("period", ""))
                    period_totals[period] = period_totals.get(period, Decimal("0")) + value
                ordered_periods = sorted(period_totals)
                if len(ordered_periods) >= 2:
                    first = period_totals[ordered_periods[0]]
                    last = period_totals[ordered_periods[-1]]
                    add(first)
                    add(last)
                    add(last - first)

        if wants_margin:
            try:
                revenue = sum((decimal_value(row, "revenue") for row in selected), Decimal("0"))
                cost = sum((decimal_value(row, "cost") for row in selected), Decimal("0"))
                if revenue:
                    add((revenue - cost) / revenue * Decimal("100"))
            except (KeyError, MetricValidationError):
                continue

    return values


def _rows_for_finding(
    finding: Finding,
    evidence: list[EvidenceItem],
    metric_results: list[dict[str, Any]],
    all_records: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    records_by_id = {row["record_id"]: row for row in all_records or []}
    rows: dict[str, dict[str, Any]] = {}
    for source_id in finding.source_ids:
        row = records_by_id.get(source_id)
        if row is not None:
            rows[source_id] = row

    metric_ids = set(finding.metric_ids)
    for metric in metric_results:
        if metric["metric_id"] in metric_ids:
            for row in metric.get("source_rows") or []:
                rows[row["record_id"]] = row

    if not rows:
        evidence_map = {item.source_id: item for item in evidence}
        for source_id in finding.source_ids:
            item = evidence_map.get(source_id)
            if item is None or item.source_type != "record":
                continue
            parsed: dict[str, Any] = {"record_id": source_id}
            for field in ("revenue", "units", "cost"):
                match = re.search(rf"\b{field}\s+([0-9,]+(?:\.[0-9]+)?)\b", item.content, re.IGNORECASE)
                if match:
                    parsed[field] = match.group(1).replace(",", "")
            if len(parsed) > 1:
                rows[source_id] = parsed
    return list(rows.values())


def _computed_results_for_finding(
    finding: Finding,
    metric_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if finding.metric_ids:
        return [metric for metric in metric_results if metric["metric_id"] in finding.metric_ids]

    cited_ids = set(finding.source_ids)
    claim_text = finding.claim.casefold()
    metric_fields = {
        "revenue": ("revenue", "sales"),
        "units": ("units", "unit"),
        "cost": ("cost",),
        "margin": ("margin",),
    }
    return [
        metric
        for metric in metric_results
        if cited_ids.intersection(metric.get("source_ids") or [])
        and any(
            term in claim_text
            for field, terms in metric_fields.items()
            if field in str((metric.get("result") or {}).get("metric", "")).casefold()
            for term in terms
        )
    ]


def validate_findings_grounding(
    findings: list[Finding],
    evidence: list[EvidenceItem],
    min_overlap_ratio: float = 0.25,
    metric_results: list[dict[str, Any]] | None = None,
    all_records: list[dict[str, Any]] | None = None,
) -> tuple[list[Finding], list[ReviewFlag]]:
    """Verify source IDs exist in retrieved evidence and check term overlap."""
    evidence_map = {item.source_id: item for item in evidence}
    updated: list[Finding] = []
    flags: list[ReviewFlag] = []

    for idx, finding in enumerate(findings):
        f = finding.model_copy(deep=True)
        valid_ids = [sid for sid in f.source_ids if sid in evidence_map]
        invalid_ids = [sid for sid in f.source_ids if sid not in evidence_map]

        if invalid_ids:
            f.status = "unsupported"
            f.note = (f.note + " " if f.note else "") + f"Invalid cited source IDs: {invalid_ids}."
            flags.append(
                ReviewFlag(
                    claim_index=idx,
                    source_ids=invalid_ids,
                    severity="error",
                    reason=f"Cited source ID(s) not present in retrieved evidence: {invalid_ids}",
                )
            )
            f.source_ids = valid_ids

        if not valid_ids:
            f.status = "unsupported"
            if not invalid_ids:
                flags.append(
                    ReviewFlag(
                        claim_index=idx,
                        source_ids=[],
                        severity="error",
                        reason="Finding has no valid cited source IDs.",
                    )
                )
            updated.append(f)
            continue

        claim_tokens = set(tokenize(f.claim))
        cited_text = " ".join(evidence_map[sid].content for sid in valid_ids)
        cited_tokens = set(tokenize(cited_text))
        overlap = (len(claim_tokens & cited_tokens) / len(claim_tokens)) if claim_tokens else 0.0

        claim_nums = _numbers_in_text(f.claim)
        cited_metrics = _computed_results_for_finding(f, metric_results or [])
        supported_nums = _numbers_in_text(cited_text)
        supported_nums.update(_computed_numbers(cited_metrics))
        supported_nums.update(
            _numbers_supported_by_rows(
                _rows_for_finding(f, evidence, metric_results or [], all_records),
                f.claim,
            )
        )
        missing_nums = sorted(claim_nums - supported_nums)

        if missing_nums:
            f.status = "uncertain" if f.status == "supported" else f.status
            flags.append(
                ReviewFlag(
                    claim_index=idx,
                    source_ids=valid_ids,
                    severity="warning",
                    reason=f"Numeric value(s) {missing_nums} not found verbatim in cited source(s).",
                )
            )
        elif overlap < min_overlap_ratio:
            f.status = "uncertain" if f.status == "supported" else f.status
            flags.append(
                ReviewFlag(
                    claim_index=idx,
                    source_ids=valid_ids,
                    severity="warning",
                    reason=f"Low term overlap ({overlap:.2f} < {min_overlap_ratio:.2f}) with cited evidence.",
                )
            )

        updated.append(f)

    return updated, flags


def _detect_cross_doc_conflicts(
    question: str,
    evidence: list[EvidenceItem],
    findings: list[Finding],
    metric_results: list[dict[str, Any]] | None = None,
    all_records: list[dict[str, Any]] | None = None,
) -> tuple[list[ReviewFlag], list[str]]:
    """Flag omitted relevant documents (with unreported numbers) or conflicting numeric values across docs."""
    metric_source_ids = {
        source_id
        for metric in metric_results or []
        for source_id in metric.get("source_ids") or []
    }
    record_by_id = {record["record_id"]: record for record in all_records or []}
    metric_filters = [
        (metric.get("arguments") or {}).get("filters") or {}
        for metric in metric_results or []
    ]

    def is_within_metric_scope(item: EvidenceItem) -> bool:
        if not metric_results:
            return True
        if item.source_id in metric_source_ids:
            return True
        row = record_by_id.get(item.source_id)
        if row is None:
            return False
        for filters in metric_filters:
            matched = True
            for field, value in filters.items():
                if field == "period":
                    periods = WorkflowPipeline._period_filter_values(value)
                    if periods is not None:
                        matched = str(row[field]) in periods
                    else:
                        matched = str(row[field]).casefold() == value.strip().casefold()
                else:
                    matched = str(row[field]).casefold() == value.strip().casefold()
                if not matched:
                    break
            if matched:
                return True
        return False

    q_tokens = set(tokenize(question)) - {
        "many", "much", "time", "times", "what", "when", "does", "will", "about", "there", "give", "which", "have",
    }
    if not q_tokens:
        return [], []

    evidence_map = {item.source_id: item for item in evidence}
    min_match = 2 if len(q_tokens) >= 3 else 1
    cited_doc_ids = {
        evidence_map[sid].doc_id
        for f in findings
        for sid in f.source_ids
        if sid in evidence_map
    }
    if not cited_doc_ids:
        return [], []

    cited_nums = set().union(*(_numbers_in_text(f.claim) for f in findings)) if findings else set()

    relevant_by_doc: dict[str, list[EvidenceItem]] = {}
    for item in evidence:
        item_tokens = set(tokenize(f"{item.title} {item.content}"))
        overlap_count = len(q_tokens & item_tokens)
        required = 1 if item.source_type == "record" else min_match
        if overlap_count >= required:
            relevant_by_doc.setdefault(item.doc_id, []).append(item)

    flags: list[ReviewFlag] = []
    conflicts: list[str] = []

    # Check if any relevant uncited document/CSV record contains numeric values NOT already covered by cited findings
    omitted_sources: list[str] = []
    cited_source_ids = {sid for finding in findings for sid in finding.source_ids}
    for doc_id, items in sorted(relevant_by_doc.items()):
        if doc_id == "computed_metrics" and metric_results:
            continue
        if doc_id in cited_doc_ids:
            # Also check individual CSV records in records.csv that carry distinct metric values
            if doc_id == "records.csv":
                uncited_recs = [
                    item for item in items
                    if item.source_type == "record"
                    and item.source_id not in cited_source_ids
                    and item.source_id not in metric_source_ids
                    and is_within_metric_scope(item)
                ]
                for rec in uncited_recs:
                    if item_has_new_number([rec], cited_nums, q_tokens) and len(q_tokens & set(tokenize(f"{rec.title} {rec.content}"))) >= 2:
                        omitted_sources.append(f"{rec.doc_id}:{rec.source_id}")
            continue
        if doc_id == "records.csv":
            uncovered_records = [
                item for item in items
                if (
                    item.source_type == "record"
                    and item.source_id not in metric_source_ids
                    and is_within_metric_scope(item)
                )
            ]
            rec_ids = [
                item.source_id for item in uncovered_records
                if item_has_new_number([item], cited_nums, q_tokens)
            ]
            if rec_ids:
                omitted_sources.append(f"records.csv({', '.join(rec_ids[:3])})")
        elif (
            item_has_new_number(items, cited_nums, q_tokens)
            and any(
                _document_scope_matches_metric(item, question, metric_results or [], all_records or [])
                for item in items
            )
        ):
            omitted_sources.append(doc_id)

    if omitted_sources:
        msg = (
            f"Multiple sources match this question, but relevant source(s) with distinct values were omitted: "
            f"{omitted_sources}. Report each source's value (including records.csv) with its source ID and flag any conflict."
        )
        conflicts.append(msg)
        flags.append(ReviewFlag(claim_index=0, source_ids=omitted_sources, severity="warning", reason=msg))

    # Check if cited documents give different numeric values without acknowledging conflict/difference
    cited_text_all = " ".join(f"{f.claim} {f.note}" for f in findings).lower()
    mentions_conflict = any(
        kw in cited_text_all
        for kw in (
            "conflict", "differ", "whereas", "while", "however", "varies", "vary",
            "separate", "instead", "contrast", "scope", "contradict", "except",
        )
    )
    doc_numbers: dict[str, set[str]] = {}
    for doc_id in cited_doc_ids:
        if doc_id == "records.csv" and metric_results:
            continue
        doc_evidence = [
            evidence_map[sid]
            for finding in findings
            for sid in finding.source_ids
            if sid in evidence_map and evidence_map[sid].doc_id == doc_id
        ]
        if (
            metric_results
            and doc_id not in {"records.csv", "computed_metrics"}
            and not any(
                _document_scope_matches_metric(item, question, metric_results, all_records or [])
                for item in doc_evidence
            )
        ):
            continue
        for f in findings:
            if any(sid in evidence_map and evidence_map[sid].doc_id == doc_id for sid in f.source_ids):
                nums = _numbers_in_text(f.claim)
                if nums:
                    doc_numbers.setdefault(doc_id, set()).update(nums)

    if len(doc_numbers) >= 2:
        unique_sets = {frozenset(v) for v in doc_numbers.values()}
        if len(unique_sets) > 1 and not mentions_conflict:
            detail = ", ".join(f"{d}: {sorted(ns)}" for d, ns in sorted(doc_numbers.items()))
            msg = f"Potential cross-document conflict detected ({detail}); clarify scope or conflict between sources."
            conflicts.append(msg)
            flags.append(ReviewFlag(claim_index=0, source_ids=sorted(doc_numbers.keys()), severity="warning", reason=msg))

    return flags, conflicts


def item_has_new_number(items: list[EvidenceItem], cited_nums: set[str], q_tokens: set[str]) -> bool:
    """Return True if an uncited doc chunk/record contains a metric number not yet reported."""
    for it in items:
        if it.source_type == "record":
            # Extract metric value from record text (ignore record_id/date digits)
            m = re.search(
                r"\b([0-9]+(?:\.[0-9]+)?)\s*(?:seconds|minutes|hours|days|ms|rpm|percent|count|retries|times|s)\b",
                it.content.lower(),
            )
            if not m:
                for field in ("revenue", "units", "cost"):
                    if field in q_tokens or (field == "units" and "unit" in q_tokens):
                        m = re.search(
                            rf"\b{field}\s+([0-9]+(?:\.[0-9]+)?)\b",
                            it.content.lower(),
                        )
                        if m:
                            break
            if (
                m
                and _numbers_in_text(m.group(1)).isdisjoint(cited_nums)
                and len(q_tokens & set(tokenize(f"{it.title} {it.content}"))) >= 2
            ):
                return True
        else:
            # Keep unrelated numbers in other paragraphs from appearing to answer the query.
            for segment in re.split(r"(?<=[.!?])\s+|\n+", it.content):
                segment = re.sub(r"^\s*\d+[.)](?:\s+|$)", "", segment)
                if len(q_tokens & set(tokenize(f"{it.title} {segment}"))) < 2:
                    continue
                cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "", segment)
                cleaned = re.sub(r"\b[A-Z]+-\d+\b", "", cleaned)
                cleaned = re.sub(r"#C\d+\b", "", cleaned)
                nums = _numbers_in_text(cleaned)
                if nums - cited_nums:
                    return True
    return False


def _document_scope_matches_metric(
    item: EvidenceItem,
    question: str,
    metric_results: list[dict[str, Any]],
    all_records: list[dict[str, Any]],
) -> bool:
    if not metric_results:
        return True

    question_lower = question.casefold()
    known_dimensions = {
        dimension: {
            str(row[dimension]).casefold()
            for row in all_records
            if row.get(dimension)
        }
        for dimension in ("region", "product", "channel")
    }
    document_text = f"{item.title}\n{item.content}".casefold()
    document_dimensions = {
        dimension: {value for value in values if value in document_text}
        for dimension, values in known_dimensions.items()
    }
    document_periods: set[str] = set()
    for year, month in re.findall(r"\b(20\d{2})-(\d{2})\b", document_text):
        document_periods.add(f"{year}-{month}")
    for month_name, year in re.findall(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
        document_text,
        flags=re.IGNORECASE,
    ):
        periods = WorkflowPipeline._period_filter_values(f"{month_name} {year}")
        if periods:
            document_periods.update(periods)

    question_measures = {
        field
        for field, terms in {
            "revenue": ("revenue", "sales"),
            "cost": ("cost",),
            "units": ("unit",),
            "margin": ("margin",),
        }.items()
        if any(term in question_lower for term in terms)
    }
    query_dimensions = {
        dimension
        for dimension in ("region", "product", "channel")
        if dimension in question_lower
    }
    query_dimensions.update(
        dimension
        for dimension, values in known_dimensions.items()
        if any(value in question_lower for value in values)
    )

    for metric in metric_results:
        arguments = metric.get("arguments") or {}
        filters = arguments.get("filters") or {}
        group_by = arguments.get("group_by")
        expected_dimensions = query_dimensions | set(filters)
        if group_by:
            expected_dimensions.add(group_by)

        result_metric = str((metric.get("result") or {}).get("metric", "")).casefold()
        metric_measure = next(
            (field for field in ("revenue", "cost", "units", "margin") if field in result_metric),
            None,
        )
        if metric_measure not in question_measures or metric_measure not in document_text:
            continue

        for dimension, mentioned_values in document_dimensions.items():
            if mentioned_values and dimension not in expected_dimensions:
                break
            filter_value = filters.get(dimension)
            if filter_value and mentioned_values and filter_value.casefold() not in mentioned_values:
                break
        else:
            period_filter = filters.get("period")
            if period_filter:
                expected_periods = WorkflowPipeline._period_filter_values(period_filter)
                if expected_periods and document_periods and not (expected_periods & document_periods):
                    continue
                if expected_periods and not document_periods:
                    continue

            segments = re.split(r"(?<=[.!?])\s+|\n+", item.content)
            has_asserted_value = any(
                _numbers_in_text(segment)
                and re.search(
                    r"\b(?:was|is|equals?|totaled|totals|at)\b",
                    segment,
                    re.IGNORECASE,
                )
                and metric_measure in segment.casefold()
                for segment in segments
            )
            if has_asserted_value:
                return True
    return False


def _numbers_in_text(text: str) -> set[str]:
    cleaned = re.sub(r"\b\d{4}-\d{2}(?:-\d{2})?\b", " ", text)
    cleaned = re.sub(r"\b(?:19|20)\d{2}\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:REC|BI)-[A-Z0-9-]+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"#C\d+\b", " ", cleaned, flags=re.IGNORECASE)
    found: set[str] = set()
    for raw in re.findall(
        r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?%?",
        cleaned,
    ):
        try:
            number = Decimal(raw.rstrip("%").replace(",", ""))
        except InvalidOperation:
            continue
        if number.is_finite():
            found.add(str(number.normalize()))
    return found


def _computed_numbers(metric_results: list[dict[str, Any]]) -> set[str]:
    values: set[str] = set()
    for metric in metric_results:
        result = metric.get("result") or {}
        candidates = [
            result.get("value"), result.get("revenue"), result.get("cost"),
            result.get("row_count"), result.get("from_value"), result.get("to_value"),
            result.get("change"),
        ]
        candidates.extend(group.get("value") for group in result.get("groups", []))
        candidates.extend(group.get("row_count") for group in result.get("groups", []))
        for value in candidates:
            if value is not None:
                values.update(_numbers_in_text(str(value)))
    return values


def _computed_numbers_for_text(
    metric_results: list[dict[str, Any]],
    text: str,
) -> set[str]:
    values = _computed_numbers(metric_results)
    lower_text = text.casefold()
    if not any(
        term in lower_text
        for term in ("difference", "gap", "higher", "lower", "more than", "less than", "exceeded", "greater")
    ):
        return values

    for metric in metric_results:
        groups = metric.get("result", {}).get("groups") or []
        group_values: list[Decimal] = []
        for group in groups:
            try:
                group_values.append(Decimal(str(group["value"])))
            except (KeyError, InvalidOperation):
                continue
        for index, left in enumerate(group_values):
            for right in group_values[index + 1:]:
                values.update(_numbers_in_text(str(abs(left - right))))
    return values


def validate_computed_metrics(
    analyst: AnalystOutput,
    metric_results: list[dict[str, Any]],
    evidence: list[EvidenceItem] | None = None,
    all_records: list[dict[str, Any]] | None = None,
) -> tuple[AnalystOutput, list[ReviewFlag]]:
    """Check numeric claims against metrics or calculations reproducible from cited rows."""
    if not metric_results:
        return analyst, []

    metric_map = {result["metric_id"]: result for result in metric_results}
    checked = analyst.model_copy(deep=True)
    flags: list[ReviewFlag] = []

    for index, finding in enumerate(checked.findings):
        linked = [metric_map[mid] for mid in finding.metric_ids if mid in metric_map]
        missing_ids = [mid for mid in finding.metric_ids if mid not in metric_map]
        if missing_ids:
            finding.status = "unsupported"
            flags.append(
                ReviewFlag(
                    claim_index=index,
                    source_ids=missing_ids,
                    severity="error",
                    reason=f"Unknown computed metric ID(s): {missing_ids}",
                )
            )
            continue

        claim_numbers = _numbers_in_text(finding.claim)
        if claim_numbers:
            applicable = linked or _computed_results_for_finding(finding, metric_results)
            allowed = _computed_numbers_for_text(applicable, finding.claim)
            cited_rows = _rows_for_finding(
                finding,
                evidence or [],
                metric_results,
                all_records,
            )
            allowed.update(_numbers_supported_by_rows(cited_rows, finding.claim))
            unexpected = claim_numbers - allowed
            if unexpected:
                finding.status = "uncertain" if finding.status == "supported" else finding.status
                flags.append(
                    ReviewFlag(
                        claim_index=index,
                        source_ids=[result["metric_id"] for result in linked] or finding.source_ids,
                        severity="warning",
                        reason=(
                            f"Claim number(s) {sorted(unexpected)} are not supported by the cited Python "
                            "metric or reproducible from cited source rows."
                        ),
                    )
                )

    all_cited_rows = {
        row["record_id"]: row
        for finding in checked.findings
        for row in _rows_for_finding(finding, evidence or [], metric_results, all_records)
    }
    for text in [checked.summary, *checked.insights]:
        allowed = _computed_numbers_for_text(metric_results, text)
        allowed.update(_numbers_supported_by_rows(list(all_cited_rows.values()), text))
        unexpected = _numbers_in_text(text) - allowed
        if unexpected:
            flags.append(
                ReviewFlag(
                    claim_index=0,
                    source_ids=[],
                    severity="warning",
                    reason=f"Summary/insight number(s) {sorted(unexpected)} do not match any computed metric.",
                )
            )
            break

    for index, chart in enumerate(checked.charts):
        if chart.metric_id not in metric_map:
            flags.append(
                ReviewFlag(
                    claim_index=index,
                    source_ids=[chart.metric_id],
                    severity="error",
                    reason=f"Chart references unknown computed metric '{chart.metric_id}'.",
                )
            )

    return checked, flags


def _llm_flag_is_substantiated(
    flag: ReviewFlag,
    findings: list[Finding],
    summary: str,
    insights: list[str],
    evidence: list[EvidenceItem],
    metric_results: list[dict[str, Any]],
    all_records: list[dict[str, Any]],
) -> bool:
    reason = flag.reason.casefold()
    if flag.severity != "warning":
        return True

    if any(term in reason for term in ("numeric", "number", "value", "metric")):
        if "summary" in reason or "insight" in reason:
            claimed_numbers = set().union(
                *(_numbers_in_text(text) for text in [summary, *insights])
            )
            source_rows = {
                row["record_id"]: row
                for finding in findings
                for row in _rows_for_finding(finding, evidence, metric_results, all_records)
            }
            supported = _computed_numbers_for_text(metric_results, " ".join([summary, *insights]))
            supported.update(_numbers_supported_by_rows(list(source_rows.values()), " ".join([summary, *insights])))
            if claimed_numbers and claimed_numbers.issubset(supported):
                return False
        if 0 <= flag.claim_index < len(findings):
            finding = findings[flag.claim_index]
            claim_numbers = _numbers_in_text(finding.claim)
            linked = _computed_results_for_finding(finding, metric_results)
            supported = _computed_numbers_for_text(linked, finding.claim)
            supported.update(
                _numbers_supported_by_rows(
                    _rows_for_finding(finding, evidence, metric_results, all_records),
                    finding.claim,
                )
            )
            if claim_numbers and claim_numbers.issubset(supported):
                return False

    if (
        "conflict" in reason
        and "records.csv" in reason
        and "computed_metrics" in reason
        and metric_results
        and all(
            source_id in {"records.csv", "computed_metrics"}
            or source_id.startswith(("REC-", "METRIC-"))
            for source_id in flag.source_ids
        )
    ):
        return False
    return True


# --- Multi-Agent Pipeline ---

class WorkflowPipeline:
    """Orchestrates Planner -> Retriever (tool) -> Analyst -> Reviewer with SQLite persistence."""

    def __init__(
        self,
        store: Store | None = None,
        llm: LLMClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or (store.settings if store else get_settings())
        self.store = store or Store(self.settings)
        self.llm = llm or LLMClient(self.settings)

    @staticmethod
    def _period_filter_values(value: str) -> set[str] | None:
        month_numbers = {
            name.casefold(): month
            for month in range(1, 13)
            for name in (calendar.month_name[month], calendar.month_abbr[month])
        }
        normalized = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}", normalized):
            return {normalized}

        iso_range_match = re.fullmatch(
            r"(\d{4})-(\d{2})\s*(?:-|to|through)\s*(\d{4})-(\d{2})",
            normalized,
            flags=re.IGNORECASE,
        )
        if iso_range_match:
            start_year, start_month, end_year, end_month = map(int, iso_range_match.groups())
            if start_year == end_year and 1 <= start_month <= end_month <= 12:
                return {
                    f"{start_year}-{month:02d}"
                    for month in range(start_month, end_month + 1)
                }

        period_parts = [part.strip() for part in normalized.split(",")]
        if len(period_parts) > 1:
            parsed_periods: set[str] = set()
            for part in period_parts:
                part_match = re.fullmatch(r"([A-Za-z]+)[ -](\d{2}|\d{4})", part)
                if not part_match:
                    parsed_periods.clear()
                    break
                month_name, year_text = part_match.groups()
                month = month_numbers.get(month_name.casefold())
                year = int(year_text)
                if month is None:
                    parsed_periods.clear()
                    break
                if len(year_text) == 2:
                    year += 2000
                parsed_periods.add(f"{year}-{month:02d}")
            if parsed_periods:
                return parsed_periods

        short_month_match = re.fullmatch(r"([A-Za-z]+)[ -](\d{2})", normalized)
        if short_month_match:
            month = month_numbers.get(short_month_match.group(1).casefold())
            if month is not None:
                return {f"{2000 + int(short_month_match.group(2))}-{month:02d}"}

        range_match = re.fullmatch(
            r"([A-Za-z]+)\s*(?:-|to|through)\s*([A-Za-z]+)\s+(\d{4})",
            normalized,
            flags=re.IGNORECASE,
        )
        if range_match:
            first_name, last_name, year = range_match.groups()
            first = month_numbers.get(first_name.casefold())
            last = month_numbers.get(last_name.casefold())
            if first is not None and last is not None and first <= last:
                return {f"{year}-{month:02d}" for month in range(first, last + 1)}

        month_match = re.fullmatch(r"([A-Za-z]+)\s+(\d{4})", normalized)
        if month_match:
            month = month_numbers.get(month_match.group(1).casefold())
            if month is not None:
                return {f"{month_match.group(2)}-{month:02d}"}
        return None

    def _calculate_metric(self, arguments: dict[str, Any], metric_id: str) -> dict[str, Any]:
        try:
            request = MetricToolArguments.model_validate(arguments)
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid metric tool arguments: {exc}") from exc
        try:
            valid_filters = {"region", "product", "channel", "period"}
            unknown_filters = sorted(set(request.filters) - valid_filters)
            if unknown_filters:
                raise MetricValidationError(f"Unsupported metric filter(s): {unknown_filters}")

            def matches_filter(row: dict[str, Any], field: str, value: str) -> bool:
                if field == "period":
                    periods = self._period_filter_values(value)
                    if periods is not None:
                        return str(row[field]) in periods
                row_value = str(row[field]).strip().casefold()
                filter_value = value.strip().casefold()
                if row_value == filter_value:
                    return True
                if field in {"region", "product", "channel"}:
                    return bool(row_value) and re.search(
                        rf"(?:^|[^a-z0-9]){re.escape(row_value)}(?:$|[^a-z0-9])",
                        filter_value,
                    )
                return False

            effective_filters = dict(request.filters)
            known_records = self.store.list_records()
            dimension_values = {
                dimension: sorted({
                    str(row[dimension]).strip()
                    for row in known_records
                    if str(row.get(dimension, "")).strip()
                })
                for dimension in ("region", "product", "channel")
            }
            for field, value in list(request.filters.items()):
                if field not in dimension_values:
                    continue
                normalized = value.strip().casefold()
                if any(str(row.get(field, "")).strip().casefold() == normalized for row in known_records):
                    continue
                parsed_field_value: str | None = None
                for dimension, known_values in dimension_values.items():
                    for known_value in known_values:
                        if re.search(
                            rf"(?:^|[^a-z0-9]){re.escape(known_value.casefold())}(?:$|[^a-z0-9])",
                            normalized,
                        ):
                            effective_filters.setdefault(dimension, known_value)
                            if dimension == field:
                                parsed_field_value = known_value
                if parsed_field_value:
                    effective_filters[field] = parsed_field_value
                else:
                    effective_filters.pop(field, None)

            rows = [
                row for row in self.store.list_records()
                if all(matches_filter(row, field, value) for field, value in effective_filters.items())
            ]
            if not rows:
                raise NoMatchingRowsError(f"No source rows match metric filters: {request.filters}")

            metric = request.metric
            if metric.startswith("sum_"):
                result = sum_metric(rows, metric.removeprefix("sum_"))
            elif metric.startswith("average_"):
                result = average_metric(rows, metric.removeprefix("average_"))
            elif metric == "gross_margin_percent":
                result = calculate_margin(rows)
            elif metric == "period_change_revenue":
                result = calculate_period_change(rows, "revenue")
            else:
                if request.group_by is None:
                    raise MetricValidationError(f"{metric} requires group_by")
                result = calculate_group_totals(rows, request.group_by, metric.removeprefix("group_"))
        except MetricValidationError as exc:
            raise ValidationError(str(exc)) from exc

        columns = (
            "record_id", "region", "product", "channel", "period",
            "revenue", "units", "cost", "owner", "updated_at", "source_file",
        )
        source_rows = [{key: row[key] for key in columns} for row in rows]
        return {
            "metric_id": metric_id,
            "tool_name": "calculate_bi_metric",
            "arguments": request.model_copy(update={"filters": effective_filters}).model_dump(),
            "result": result,
            "source_ids": [row["record_id"] for row in source_rows],
            "source_rows": source_rows,
        }

    def _run_metric_tools(
        self,
        question: str,
        instructions: str,
        plan: PlanOutput,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not plan.needs_csv:
            return [], []

        system_prompt = (
            "You select deterministic BI metric tools. Choose only tools and filters relevant to the request. "
            "Never calculate, estimate, or provide metric values; Python performs every calculation. "
            "Use a group metric when the user asks for a comparison or breakdown. "
            "For average requests, use average_revenue, average_units, or average_cost based on the requested measure; "
            "for comparisons across regions, products, or channels, issue one exact filtered average call per requested dimension value. "
            "Return tool calls only."
        )
        user_prompt = (
            f"Question: {question}\nInstructions: {instructions or 'None'}\n"
            f"Planner goal: {plan.goal}\n"
            "Available row fields: region, product, channel, period, revenue, units, cost.\n"
            "Use exact filters where the request names a dimension or period. "
            "For average requests, select an average_* metric. For revenue change/trend across periods, "
            "select period_change_revenue and filter period to the requested month range; Python returns the "
            "first/last totals, signed change, and direction."
        )
        response = self.llm.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            tools=[BI_METRIC_TOOL_SCHEMA],
            tool_choice="auto",
            temperature=0.0,
        )
        message = ((response.get("choices") or [{}])[0]).get("message") or {}
        calls = message.get("tool_calls") or []
        if not calls:
            raise NoMetricToolsRequestedError(
                "Planner requested CSV metrics, but the model returned no metric tool calls"
            )
        records = self.store.list_records()
        dimension_values = {
            dimension: sorted({
                str(row[dimension]).strip()
                for row in records
                if str(row.get(dimension, "")).strip()
            })
            for dimension in ("region", "product", "channel")
        }
        question_lower = question.casefold()
        expanded_calls: list[dict[str, Any]] = list(calls)
        for call in calls:
            function = call.get("function") or {}
            if function.get("name") != "calculate_bi_metric":
                continue
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                continue
            metric = arguments.get("metric")
            filters = arguments.get("filters") or {}
            if not isinstance(arguments, dict) or not isinstance(metric, str) or not metric.startswith("average_"):
                continue
            for dimension, known_values in dimension_values.items():
                requested_values = [
                    value for value in known_values
                    if re.search(rf"(?:^|[^a-z0-9]){re.escape(value.casefold())}(?:$|[^a-z0-9])", question_lower)
                ]
                if len(requested_values) < 2:
                    continue
                selected_values = {
                    str(filters.get(dimension, "")).strip().casefold()
                }
                for selected_call in calls:
                    selected_function = selected_call.get("function") or {}
                    try:
                        selected_arguments = json.loads(selected_function.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        continue
                    selected_filters = selected_arguments.get("filters") or {}
                    if (
                        selected_arguments.get("metric") == metric
                        and isinstance(selected_filters, dict)
                        and dimension in selected_filters
                    ):
                        selected_values.add(str(selected_filters[dimension]).strip().casefold())
                for requested_value in requested_values:
                    if requested_value.casefold() in selected_values:
                        continue
                    expanded_arguments = {
                        "metric": metric,
                        "filters": {
                            **filters,
                            dimension: requested_value,
                        },
                    }
                    expanded_calls.append({
                        "id": f"auto-{len(expanded_calls)}",
                        "type": "function",
                        "function": {
                            "name": "calculate_bi_metric",
                            "arguments": json.dumps(expanded_arguments),
                        },
                    })
        calls = expanded_calls
        max_calls = int(self.settings.rules.get("metrics", {}).get("max_tool_calls", 8))
        if len(calls) > max_calls:
            raise LLMError(f"The model requested more than {max_calls} metric tool calls; narrow the request")

        results: list[dict[str, Any]] = []
        tool_log: list[dict[str, Any]] = []
        seen_arguments: set[str] = set()
        for call in calls:
            function = call.get("function") or {}
            if function.get("name") != "calculate_bi_metric":
                raise LLMError(f"Unsupported metric tool call: {function.get('name') or 'unnamed'}")
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError as exc:
                raise LLMError("Metric tool arguments were not valid JSON") from exc
            if not isinstance(arguments, dict):
                raise LLMError("Metric tool arguments must be a JSON object")
            canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
            if canonical in seen_arguments:
                continue
            seen_arguments.add(canonical)
            metric_id = f"METRIC-{len(results) + 1:03d}"
            result = self._calculate_metric(arguments, metric_id)
            results.append(result)
            tool_log.append(
                {
                    "call_id": call.get("id"),
                    "metric_id": metric_id,
                    "arguments": result["arguments"],
                    "source_ids": result["source_ids"],
                }
            )
        if not results:
            raise LLMError("No unique metric calculations were requested")
        return results, tool_log

    @staticmethod
    def _append_metric_evidence(
        evidence: list[EvidenceItem],
        metric_results: list[dict[str, Any]],
    ) -> list[EvidenceItem]:
        found = {item.source_id for item in evidence}
        combined = list(evidence)
        for metric in metric_results:
            for row in metric["source_rows"]:
                source_id = row["record_id"]
                if source_id in found:
                    continue
                content = " ".join(f"{key} {value}" for key, value in row.items())
                combined.append(
                    EvidenceItem(
                        source_id=source_id,
                        source_type="record",
                        doc_id=row["source_file"],
                        title=f"{row['region']} {row['product']} {row['period']}",
                        content=content,
                        score=0.0,
                        subquery="[metric_tool_source_row]",
                    )
                )
                found.add(source_id)
            metric_id = metric["metric_id"]
            if metric_id not in found:
                combined.append(
                    EvidenceItem(
                        source_id=metric_id,
                        source_type="metric",
                        doc_id="computed_metrics",
                        title=metric["result"]["metric"],
                        content=json.dumps(metric["result"], sort_keys=True),
                        score=0.0,
                        subquery="[python_metric_result]",
                    )
                )
                found.add(metric_id)
        return combined

    @staticmethod
    def _build_charts(
        requests: list[ChartRequest],
        metric_results: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        metrics = {metric["metric_id"]: metric for metric in metric_results}
        charts = []
        for request in requests:
            metric = metrics.get(request.metric_id)
            if not metric:
                continue
            result = metric["result"]
            groups = result.get("groups") or []
            labels = [group["group"] for group in groups] if groups else [result["metric"]]
            values = [group["value"] for group in groups] if groups else [result["value"]]
            charts.append(
                {
                    "chart_type": request.chart_type,
                    "title": request.title,
                    "metric_id": request.metric_id,
                    "labels": labels,
                    "values": values,
                }
            )
        return charts

    def _plan(self, question: str, instructions: str) -> PlanOutput:
        max_sq = int(self.settings.rules.get("agents", {}).get("max_subqueries", 4))
        system_prompt = (
            "You are the Planner agent for a business intelligence platform. "
            "Break the user's request into focused BM25 search subqueries (exact terms, product names, "
            "document IDs, metrics). For questions about causes, violations, comparisons, or policies, include "
            "section-level terms (e.g. 'root cause', 'rules', 'policy', 'limits', 'action', 'exception'). "
            "Set needs_csv=true when answering requires structured business rows or calculations; never calculate "
            "numeric results in the plan. "
            "Return ONLY JSON with keys: "
            "goal (string), subqueries (list of 1 to "
            f"{max_sq} short strings), needs_csv (bool), rationale (string)."
        )
        user_prompt = f"Question: {question}\nInstructions: {instructions or 'None'}"
        return self.llm.chat_json(system_prompt, user_prompt, PlanOutput, temperature=0.0)

    def _retrieve_via_tool(
        self,
        question: str,
        plan: PlanOutput,
        retriever: RetrieverTool,
    ) -> tuple[list[EvidenceItem], list[dict[str, Any]]]:
        default_top_k = int(self.settings.rules.get("retrieval", {}).get("default_top_k", self.settings.bm25_top_k))
        tool_calls_log: list[dict[str, Any]] = []
        deduped: dict[str, EvidenceItem] = {}
        executed_queries: set[str] = set()

        def _record_hits(query: str, top_k: int) -> None:
            norm_q = query.strip().lower()
            if not norm_q or norm_q in executed_queries:
                return
            executed_queries.add(norm_q)
            hits = retriever.retrieve(query, top_k=top_k)
            tool_calls_log.append({"query": query, "top_k": top_k, "hits": len(hits)})
            for item in hits:
                existing = deduped.get(item.source_id)
                if existing is None or item.score > existing.score:
                    deduped[item.source_id] = item

        # Ask LLM to invoke the Retriever tool with focused queries
        system_prompt = (
            "You are the Retriever coordinator. Call the `retrieve_evidence` tool for every planned subquery "
            "so no relevant document is missed. You may refine keywords for BM25 recall."
        )
        user_prompt = (
            f"Original question: {question}\n"
            f"Goal: {plan.goal}\n"
            f"Planned subqueries: {json.dumps(plan.subqueries)}\n"
            f"Needs CSV metrics: {plan.needs_csv}"
        )
        try:
            data = self.llm.chat_completion(
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                tools=[RETRIEVE_TOOL_SCHEMA],
                tool_choice="auto",
                temperature=0.0,
            )
            msg = ((data.get("choices") or [{}])[0]).get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            for call in tool_calls:
                fn = call.get("function") or {}
                if fn.get("name") == "retrieve_evidence":
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    q = str(args.get("query") or "").strip()
                    tk = int(args.get("top_k") or default_top_k)
                    if q:
                        _record_hits(q, tk)
        except LLMError as exc:
            # Log fallback clearly if a provider rejects tool-calling schema
            tool_calls_log.append({"fallback_reason": str(exc)})

        # Always run every planned subquery AND the original question so partial tool calls never miss docs
        for sq in plan.subqueries:
            _record_hits(sq, default_top_k)
        _record_hits(question, default_top_k)

        # Keep top results across diverse documents (up to 12 total).
        # Allow up to 4 items from the top 2 matched documents and records.csv so multi-section docs
        # (like metadata + root cause + corrective actions) are not truncated by a tight per-doc cap.
        ranked = sorted(deduped.values(), key=lambda x: x.score, reverse=True)
        top_doc_ids: list[str] = []
        for item in ranked:
            if item.source_type == "chunk" and item.doc_id not in top_doc_ids:
                top_doc_ids.append(item.doc_id)
                if len(top_doc_ids) == 2:
                    break

        max_evidence = max(default_top_k, 12)
        selected: list[EvidenceItem] = []
        per_doc: dict[str, int] = {}
        overflow: list[EvidenceItem] = []
        for item in ranked:
            if item.source_type == "record":
                cap = 4
            elif item.doc_id in top_doc_ids:
                cap = 4
            else:
                cap = 2
            count = per_doc.get(item.doc_id, 0)
            if count < cap and len(selected) < max_evidence:
                selected.append(item)
                per_doc[item.doc_id] = count + 1
            else:
                overflow.append(item)

        # Sibling expansion: when a top matched document's header/metadata chunk (#C001 with 'Document ID:')
        # is selected, also include up to 2 substantive sibling body chunks from that same document if absent.
        selected_ids = {item.source_id for item in selected}
        for top_doc in top_doc_ids:
            has_header = any(
                it.doc_id == top_doc and "document id:" in it.content.lower()
                for it in selected
            )
            if not has_header:
                continue
            doc_chunks = retriever.store.list_chunks(top_doc)
            # Prefer substantive body chunks whose heading indicates core content, skipping #C001 metadata
            body_chunks = [c for c in doc_chunks if c["chunk_id"] not in selected_ids and "document id:" not in c["content"].lower()]
            # Rank siblings loosely by token overlap with the question/subqueries
            q_toks = set(tokenize(" ".join([question, *plan.subqueries])))
            body_chunks.sort(
                key=lambda c: (
                    len(q_toks & set(tokenize(f"{c['heading']} {c['content']}"))),
                    1 if any(k in c["heading"].lower() for k in ("root cause", "overview", "policy", "rule", "summary", "action")) else 0,
                ),
                reverse=True,
            )
            added = 0
            for ch in body_chunks:
                if added >= 2 or len(selected) >= max_evidence + 2:
                    break
                selected.append(
                    EvidenceItem(
                        source_id=ch["chunk_id"],
                        source_type="chunk",
                        doc_id=ch["doc_id"],
                        title=ch["heading"] or ch["doc_id"],
                        content=ch["content"],
                        score=0.5,
                        subquery="[doc_expansion]",
                    )
                )
                selected_ids.add(ch["chunk_id"])
                added += 1

        for item in overflow:
            if len(selected) >= max_evidence:
                break
            selected.append(item)

        evidence = sorted(selected, key=lambda x: x.score, reverse=True)
        return evidence, tool_calls_log

    def _analyze(
        self,
        question: str,
        instructions: str,
        evidence: list[EvidenceItem],
        metric_results: list[dict[str, Any]] | None = None,
    ) -> AnalystOutput:
        metric_results = metric_results or []
        max_findings = int(self.settings.rules.get("agents", {}).get("max_findings", 8))
        if not evidence:
            return AnalystOutput(
                summary="Insufficient evidence found in the indexed documents or CSV records.",
                findings=[],
                answerable=False,
                limitations=["BM25 retrieval returned zero matching chunks or records."],
            )

        evidence_block = "\n\n".join(
            f"[{item.source_id}] ({item.source_type}, doc={item.doc_id}, title={item.title}, score={item.score})\n{item.content}"
            for item in evidence
        )
        system_prompt = (
            "You are the Analyst agent. Answer ONLY from the provided evidence. "
            "Never invent facts or source IDs. Every finding must cite exact source_id values from the evidence list "
            "(e.g. BI-POLICY#C001 or REC-001). For computed claims, also cite the metric_id in metric_ids and copy the "
            "Python result without changing it; never calculate metrics yourself. "
            "For requests asking for totals, averages, comparisons, or period changes, state each requested "
            "computed result explicitly in the summary/findings; do not replace the answer with source-row detail. "
            "Do not add numeric insights unless they are present in a metric result or a cited source row. "
            "Chart requests may refer only to returned metric_ids; Python will build chart values from those results. "
            "IMPORTANT: check ALL provided documents — do NOT answer from only one "
            "document when other relevant sources also address the question or mention different values/policies. "
            "Report EACH distinct relevant value/policy as a separate finding with its exact source_id. "
            "Always include matching or conflicting structured CSV record values (`REC-...` from `records.csv`) alongside document chunks when present in evidence. "
            "Include key operational details directly stated in the same cited section that complete the answer "
            "(such as enforcement behavior, HTTP status codes/headers, error codes, thresholds, exceptions, root causes, dates, and owners). "
            "If documents or CSV records give conflicting or different values, explicitly flag the conflict/difference in the summary, "
            "finding notes, and limitations list. If the evidence does not answer the question, set answerable=false, "
            "explain what is missing in summary/limitations, and mark any uncertain/unsupported findings honestly. "
            f"Produce at most {max_findings} findings. Return ONLY JSON matching keys: "
            "summary (string), insights (list of strings), "
            "findings (list of {claim, source_ids, metric_ids, status: 'supported'|'uncertain'|'unsupported', note}), "
            "charts (list of {chart_type, title, metric_id}), answerable (bool), limitations (list of strings)."
        )
        user_prompt = (
            f"Question: {question}\n"
            f"Instructions: {instructions or 'None'}\n\n"
            f"Evidence:\n{evidence_block}\n\n"
            f"Python-computed metrics (the source of all computed numbers):\n{json.dumps(metric_results, default=str)}"
        )
        return self.llm.chat_json(system_prompt, user_prompt, AnalystOutput, temperature=0.0)

    def _review(
        self,
        question: str,
        evidence: list[EvidenceItem],
        analyst: AnalystOutput,
        metric_results: list[dict[str, Any]] | None = None,
    ) -> tuple[AnalystOutput, ReviewOutput]:
        metric_results = metric_results or []
        all_records = self.store.list_records()
        min_overlap = float(self.settings.rules.get("agents", {}).get("min_term_overlap_ratio", 0.25))
        checked_findings, det_flags = validate_findings_grounding(
            analyst.findings,
            evidence,
            min_overlap_ratio=min_overlap,
            metric_results=metric_results,
            all_records=all_records,
        )
        checked_analyst, metric_flags = validate_computed_metrics(
            analyst.model_copy(update={"findings": checked_findings}),
            metric_results,
            evidence,
            all_records,
        )
        checked_findings = checked_analyst.findings
        det_flags.extend(metric_flags)
        conflict_flags, conflicts = _detect_cross_doc_conflicts(
            question,
            evidence,
            checked_findings,
            metric_results,
            all_records,
        )
        det_flags.extend(conflict_flags)

        # LLM review cross-check when evidence & findings exist
        llm_flags: list[ReviewFlag] = []
        llm_conflicts: list[str] = []
        llm_recommendation = ""
        llm_overall_status: str | None = None
        if evidence and checked_findings:
            evidence_block = "\n".join(
                f"[{item.source_id}] {item.content}" for item in evidence
            )
            findings_block = json.dumps(
                [{"index": i, **f.model_dump()} for i, f in enumerate(checked_findings)],
                indent=2,
            )
            system_prompt = (
                "You are the Reviewer agent. Critically verify each Analyst finding against ALL evidence. "
                "For calculated claims, accept a number only when it matches a Python metric result or is exactly "
                "reproducible from the finding's cited structured source rows. Raw row values are supported by those "
                "rows even when they are not values in an aggregate metric result. "
                "Flag any unsupported, extrapolated, contradictory, or uncertain claims, and check whether essential directly attached "
                "operational details (status codes/headers, thresholds, exceptions, root causes) in the cited evidence were omitted. "
                "Do not treat source rows as conflicting with their own computed aggregate; rows are inputs to that calculation. "
                "Flag a document-versus-metric conflict only when the document asserts a different value for the same measure and scope. "
                "Do not treat rounding rules, list numbers, row IDs, or unrelated document numbers as metric conflicts. "
                "If overall_status is not 'pass', provide an actionable supporting flag or conflict. Return ONLY JSON with keys: "
                "overall_status ('pass'|'needs_review'|'insufficient_evidence'), verified_count (int), "
                "flagged_count (int), unsupported_count (int), "
                "flags (list of {claim_index, source_ids, severity: 'warning'|'error', reason}), "
                "conflicts (list of strings), recommendation (string)."
            )
            user_prompt = (
                f"Question: {question}\n\nEvidence:\n{evidence_block}\n\n"
                f"Python-computed metrics:\n{json.dumps(metric_results, default=str)}\n\n"
                f"Findings:\n{findings_block}"
            )
            try:
                llm_rev = self.llm.chat_json(system_prompt, user_prompt, ReviewOutput, temperature=0.0)
                llm_flags = llm_rev.flags
                llm_conflicts = llm_rev.conflicts
                llm_recommendation = llm_rev.recommendation
                llm_overall_status = llm_rev.overall_status
            except LLMError as exc:
                llm_flags.append(
                    ReviewFlag(claim_index=0, source_ids=[], severity="warning", reason=f"LLM review skipped: {exc}")
                )

        llm_flags = [
            flag for flag in llm_flags
            if _llm_flag_is_substantiated(
                flag,
                checked_findings,
                checked_analyst.summary,
                checked_analyst.insights,
                evidence,
                metric_results,
                all_records,
            )
        ]
        llm_conflicts = [
            conflict for conflict in llm_conflicts
            if not (
                "records.csv" in conflict.casefold()
                and "computed_metrics" in conflict.casefold()
                and not re.search(r"\b(?:BI|DOC)-[A-Z0-9-]+\b", conflict, re.IGNORECASE)
            )
        ]

        # Merge deterministic and substantiated LLM review results.
        merged_conflicts = list(dict.fromkeys(conflicts + llm_conflicts))
        merged_flags = list(det_flags)
        seen = {(fl.claim_index, fl.reason) for fl in merged_flags}
        for fl in llm_flags:
            if (fl.claim_index, fl.reason) not in seen:
                merged_flags.append(fl)
                seen.add((fl.claim_index, fl.reason))
            if fl.severity == "error" and 0 <= fl.claim_index < len(checked_findings):
                checked_findings[fl.claim_index].status = "unsupported"
            elif fl.severity == "warning" and 0 <= fl.claim_index < len(checked_findings):
                if checked_findings[fl.claim_index].status == "supported":
                    checked_findings[fl.claim_index].status = "uncertain"

        verified_count = sum(1 for f in checked_findings if f.status == "supported")
        unsupported_count = sum(1 for f in checked_findings if f.status == "unsupported")
        flagged_count = sum(1 for f in checked_findings if f.status in {"uncertain", "unsupported"})

        if not analyst.answerable or not checked_findings:
            overall: Literal["pass", "needs_review", "insufficient_evidence"] = "insufficient_evidence"
            rec = llm_recommendation or "Insufficient evidence in corpus; verify missing sources or expand dataset."
        elif (
            unsupported_count > 0
            or flagged_count > 0
            or merged_flags
            or merged_conflicts
            or (
                llm_overall_status in {"needs_review", "insufficient_evidence"}
                and bool(llm_flags or llm_conflicts)
            )
        ):
            overall = "needs_review"
            rec = llm_recommendation or "Human review required for flagged, uncertain, or conflicting findings."
        else:
            overall = "pass"
            rec = llm_recommendation or "All findings verified against retrieved evidence; ready for human approval."

        updated_analyst = checked_analyst
        review = ReviewOutput(
            overall_status=overall,
            verified_count=verified_count,
            flagged_count=flagged_count,
            unsupported_count=unsupported_count,
            flags=merged_flags,
            conflicts=merged_conflicts,
            recommendation=rec,
        )
        return updated_analyst, review

    def run(
        self,
        question: str,
        instructions: str = "",
        force: bool = False,
        actor: str = "user",
    ) -> dict[str, Any]:
        q = question.strip()
        if len(q) < 5:
            raise ValidationError("Question must be at least 5 characters long.")

        stats = self.store.stats()
        if stats["chunks"] == 0 and stats["records"] == 0:
            raise ValidationError("No indexed documents or CSV records found. Upload BI data before starting a run.")

        req_hash = sha256_text(f"{q.lower()}||{instructions.strip().lower()}||{self.store.corpus_signature()}")
        if not force:
            existing = self.store.find_run_by_request_hash(req_hash)
            if existing:
                if existing["status"] in {"failed", "interrupted"}:
                    resumed = self.resume(existing["run_id"], actor=actor)
                    return {**resumed, "duplicate": True}
                self.store.log_audit(
                    "bi_run",
                    "duplicate",
                    f"Returned existing run {existing['run_id']} for duplicate request",
                    actor=actor,
                    run_id=existing["run_id"],
                )
                return {**self._hydrate_run(existing), "duplicate": True}

        run_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
        self.store.create_run(run_id, req_hash, q, instructions.strip())
        self.store.log_audit("bi_run", "started", f"Started run {run_id}", actor=actor, run_id=run_id)
        return self._execute_run(run_id, actor=actor)

    def resume(self, run_id: str, actor: str = "user") -> dict[str, Any]:
        row = self.store.get_run(run_id)
        if not row:
            raise ValidationError(f"Run '{run_id}' not found")
        if row["status"] not in {"failed", "interrupted"}:
            raise ValidationError(f"Run '{run_id}' in status '{row['status']}' cannot be resumed")
        expected_hash = sha256_text(
            f"{row['question'].strip().lower()}||{row['instructions'].strip().lower()}||{self.store.corpus_signature()}"
        )
        if row["request_hash"] != expected_hash:
            raise ValidationError("Cannot resume this run because its source data has changed.")
        self.store.update_run(run_id, status="running", error_message=None)
        self.store.log_audit("bi_run", "resumed", f"Resuming run {run_id} from persisted checkpoints", actor=actor, run_id=run_id)
        return self._execute_run(run_id, actor=actor)

    def _execute_run(self, run_id: str, actor: str) -> dict[str, Any]:
        row = self.store.get_run(run_id)
        if row is None:
            raise ValidationError(f"Run '{run_id}' not found")
        start_time = time.perf_counter()
        calls_before = self.llm.call_count
        retries_before = self.llm.retry_count
        prior_attempts = int(row.get("attempt_count") or 0)

        try:
            plan = PlanOutput.model_validate_json(row["plan_json"]) if row.get("plan_json") else self._plan(
                row["question"], row["instructions"]
            )
            if not row.get("plan_json"):
                self.store.update_run(run_id, plan_json=plan.model_dump_json())
            self._record_decision_once(run_id, "planner", "planned", plan.model_dump())

            retriever = RetrieverTool(
                self.store,
                default_top_k=int(self.settings.rules.get("retrieval", {}).get("default_top_k", self.settings.bm25_top_k)),
                min_score=float(self.settings.rules.get("retrieval", {}).get("min_score", 0.01)),
            )
            if row.get("evidence_json"):
                evidence = [EvidenceItem.model_validate(item) for item in json.loads(row["evidence_json"])]
                tool_log = []
            else:
                evidence, tool_log = self._retrieve_via_tool(row["question"], plan, retriever)
                self.store.update_run(run_id, evidence_json=json.dumps([e.model_dump() for e in evidence]))
            self._record_decision_once(
                run_id,
                "retriever",
                "retrieved",
                {"indexed_entries": retriever.indexed_count, "hit_count": len(evidence), "tool_calls": tool_log},
            )

            if row.get("metric_results_json") is not None:
                metric_results = json.loads(row["metric_results_json"])
                metric_unanswerable_reason = None
            else:
                metric_unanswerable_reason = None
                try:
                    metric_results, metric_log = self._run_metric_tools(
                        row["question"], row["instructions"], plan
                    )
                except NoMetricEvidenceError as exc:
                    metric_results = []
                    metric_log = []
                    metric_unanswerable_reason = str(exc)
                evidence = self._append_metric_evidence(evidence, metric_results)
                self.store.update_run(
                    run_id,
                    evidence_json=json.dumps([item.model_dump() for item in evidence]),
                    metric_results_json=json.dumps(metric_results),
                )
                if plan.needs_csv:
                    self.store.record_agent_decision(
                        run_id,
                        "metric_tools",
                        "no_matching_rows" if metric_unanswerable_reason else "computed",
                        {
                            "tool_calls": metric_log,
                            "metric_results": metric_results,
                            "error": metric_unanswerable_reason,
                        },
                    )

            if row.get("metric_results_json") is not None and metric_results:
                evidence = self._append_metric_evidence(evidence, metric_results)

            current = self.store.get_run(run_id) or {}
            if metric_unanswerable_reason:
                analyst = AnalystOutput(
                    summary=f"Insufficient data: {metric_unanswerable_reason}",
                    findings=[],
                    answerable=False,
                    limitations=[metric_unanswerable_reason],
                )
                self.store.update_run(run_id, findings_json=analyst.model_dump_json())
            elif current.get("findings_json"):
                analyst = AnalystOutput.model_validate_json(current["findings_json"])
            else:
                analyst = self._analyze(
                    row["question"], row["instructions"], evidence, metric_results
                )
                self.store.update_run(run_id, findings_json=analyst.model_dump_json())
            self._record_decision_once(run_id, "analyst", "drafted", analyst.model_dump())

            checked_analyst, review = self._review(
                row["question"], evidence, analyst, metric_results
            )
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            attempts = prior_attempts + self.llm.call_count - calls_before
            retries = self.llm.retry_count - retries_before

            self.store.update_run(
                run_id,
                status="awaiting_approval",
                findings_json=checked_analyst.model_dump_json(),
                review_json=review.model_dump_json(),
                error_message=None,
                attempt_count=attempts,
                duration_ms=duration_ms,
            )
            self._record_decision_once(
                run_id,
                "reviewer",
                review.overall_status,
                {**review.model_dump(), "retries": retries},
            )
            self.store.log_audit(
                "bi_run",
                "awaiting_approval",
                f"Completed run {run_id} in {duration_ms} ms (review={review.overall_status})",
                actor=actor,
                run_id=run_id,
                metadata={
                    "duration_ms": duration_ms,
                    "attempts": attempts,
                    "retries": retries,
                    "evidence": len(evidence),
                    "metric_count": len(metric_results),
                },
            )
            return {**self._hydrate_run(self.store.get_run(run_id) or {}), "duplicate": False, "retries": retries}

        except Exception as exc:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            attempts = prior_attempts + self.llm.call_count - calls_before
            err_msg = f"{type(exc).__name__}: {exc}"
            self.store.update_run(
                run_id,
                status="failed",
                error_message=err_msg,
                attempt_count=attempts,
                duration_ms=duration_ms,
            )
            self.store.log_audit(
                "bi_run",
                "failed",
                f"Run {run_id} failed: {err_msg}",
                actor=actor,
                run_id=run_id,
                metadata={"duration_ms": duration_ms, "attempts": attempts},
            )
            raise

    def _record_decision_once(
        self,
        run_id: str,
        agent_name: str,
        decision: str,
        details: dict[str, Any],
    ) -> None:
        if any(item["agent_name"] == agent_name for item in self.store.get_agent_decisions(run_id)):
            return
        self.store.record_agent_decision(run_id, agent_name, decision, details)

    @staticmethod
    def _hydrate_run(row: dict[str, Any]) -> dict[str, Any]:
        findings = json.loads(row["findings_json"]) if row.get("findings_json") else None
        metric_results = json.loads(row["metric_results_json"]) if row.get("metric_results_json") else []
        chart_requests = [
            ChartRequest.model_validate(chart) for chart in (findings or {}).get("charts", [])
        ]
        return {
            "run_id": row["run_id"],
            "question": row["question"],
            "instructions": row["instructions"],
            "status": row["status"],
            "plan": json.loads(row["plan_json"]) if row.get("plan_json") else None,
            "evidence": json.loads(row["evidence_json"]) if row.get("evidence_json") else [],
            "findings": findings,
            "metric_results": metric_results,
            "charts": WorkflowPipeline._build_charts(chart_requests, metric_results),
            "review": json.loads(row["review_json"]) if row.get("review_json") else None,
            "error_message": row.get("error_message"),
            "attempt_count": row.get("attempt_count", 0),
            "duration_ms": row.get("duration_ms"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

