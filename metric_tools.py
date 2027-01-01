"""Deterministic metric calculations. These functions, not the LLM, compute values."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable, Mapping


class MetricValidationError(ValueError):
    pass


def _decimal(value: object, field: str) -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise MetricValidationError(f"Invalid numeric value for {field}: {value!r}") from exc
    if not result.is_finite():
        raise MetricValidationError(f"Invalid numeric value for {field}: {value!r}")
    return result


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def sum_metric(rows: Iterable[Mapping[str, object]], field: str) -> dict[str, object]:
    values = [_decimal(row[field], field) for row in rows]
    total = sum(values, Decimal("0"))
    return {"metric": f"sum_{field}", "value": str(_money(total)), "row_count": len(values)}


def average_metric(rows: Iterable[Mapping[str, object]], field: str) -> dict[str, object]:
    values = [_decimal(row[field], field) for row in rows]
    if not values:
        raise MetricValidationError(f"Cannot average empty rows for {field}")
    result = sum(values, Decimal("0")) / Decimal(len(values))
    return {"metric": f"average_{field}", "value": str(_money(result)), "row_count": len(values)}


def calculate_group_totals(
    rows: Iterable[Mapping[str, object]],
    group_field: str,
    value_field: str,
) -> dict[str, object]:
    totals: dict[str, Decimal] = {}
    counts: dict[str, int] = {}
    for row in rows:
        group = str(row[group_field]).strip()
        if not group:
            raise MetricValidationError(f"Missing group value for {group_field}")
        totals[group] = totals.get(group, Decimal("0")) + _decimal(row[value_field], value_field)
        counts[group] = counts.get(group, 0) + 1
    ordered = [
        {"group": group, "value": str(_money(total)), "row_count": counts[group]}
        for group, total in sorted(totals.items())
    ]
    return {"metric": f"{value_field}_by_{group_field}", "groups": ordered}


def calculate_period_change(
    rows: Iterable[Mapping[str, object]],
    value_field: str,
) -> dict[str, object]:
    totals: dict[str, Decimal] = {}
    counts: dict[str, int] = {}
    for row in rows:
        period = str(row["period"]).strip()
        if not period:
            raise MetricValidationError("Missing period for period-change calculation")
        totals[period] = totals.get(period, Decimal("0")) + _decimal(row[value_field], value_field)
        counts[period] = counts.get(period, 0) + 1
    ordered_periods = sorted(totals)
    if len(ordered_periods) < 2:
        raise MetricValidationError("Period change requires at least two distinct periods")

    first_period, last_period = ordered_periods[0], ordered_periods[-1]
    first_value = _money(totals[first_period])
    last_value = _money(totals[last_period])
    change = _money(last_value - first_value)
    direction = "increased" if change > 0 else "decreased" if change < 0 else "unchanged"
    return {
        "metric": f"period_change_{value_field}",
        "from_period": first_period,
        "from_value": str(first_value),
        "to_period": last_period,
        "to_value": str(last_value),
        "value": str(abs(change)),
        "change": str(change),
        "direction": direction,
        "row_count": sum(counts.values()),
    }


def calculate_margin(rows: Iterable[Mapping[str, object]]) -> dict[str, object]:
    materialized = list(rows)
    revenue = _decimal(sum_metric(materialized, "revenue")["value"], "revenue")
    cost = _decimal(sum_metric(materialized, "cost")["value"], "cost")
    if revenue == 0:
        raise MetricValidationError("Margin percentage is undefined when revenue is zero")
    margin = (revenue - cost) / revenue * Decimal("100")
    return {
        "metric": "gross_margin_percent",
        "value": str(_money(margin)),
        "revenue": str(revenue),
        "cost": str(cost),
        "row_count": len(materialized),
    }
