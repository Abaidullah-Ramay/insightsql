"""Turn result rows into a chart specification, sanity warnings and a grounded explanation.

The explanation is produced by code from the returned rows in both fixture and live mode. A language model never
writes the numbers in the answer, so the answer cannot contradict the evidence table.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from insightsql.domain.models import QueryIntent, TimeWindow
from insightsql.domain.results import ExecutionResult
from insightsql.domain.semantic import DIMENSION_VALUES, DIMENSIONS, METRICS, Metric, Unit
from insightsql.domain.timewindows import coverage_note

ChartType = Literal["kpi", "bar", "line", "table"]
ADDITIVE_METRICS = frozenset(
    {"gross_revenue", "net_revenue", "discount_amount", "refund_amount", "units_sold", "new_customers"}
)
PENDING_ORDERS_FROM = date(2026, 6, 16)
PLURALS = {
    "category": "categories",
    "product": "products",
    "region": "regions",
    "channel": "channels",
    "segment": "segments",
    "month": "months",
    "quarter": "quarters",
}


@dataclass(frozen=True)
class ChartSpec:
    type: ChartType
    y: str | None
    x: str | None = None
    series: str | None = None
    unit: Unit | None = None
    y_label: str | None = None
    x_label: str | None = None


@dataclass(frozen=True)
class Warning:
    code: str
    message: str


def format_value(value: Any, unit: Unit | None) -> str:
    if value is None:
        return "n/a"
    if not isinstance(value, int | float):
        return str(value)
    if unit == "usd":
        return f"-${abs(value):,.2f}" if value < 0 else f"${value:,.2f}"
    if unit == "percent":
        return f"{value:,.2f}%"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


def choose_chart(intent: QueryIntent | None, result: ExecutionResult) -> ChartSpec:
    """Pick the simplest honest chart for the result shape."""
    metric = METRICS.get(intent.metric) if intent else None
    if has_no_data(intent, result):
        return ChartSpec("table", y=metric.key if metric else None, unit=metric.unit if metric else None)
    names = [c.name for c in result.columns]
    if metric and metric.key in names:
        dims = [d for d in (intent.dimensions if intent else []) if d in names]
        label = metric.label
        if not dims:
            return ChartSpec("kpi", y=metric.key, unit=metric.unit, y_label=label)
        temporal = [d for d in dims if DIMENSIONS[d].temporal]
        if temporal:
            series = next((d for d in dims if d not in temporal), None)
            periods = {row[names.index(temporal[0])] for row in result.rows}
            if len(periods) < 2:
                # A single period is not a trend: show the value, or compare the other breakdown.
                if series is None:
                    return ChartSpec("kpi", y=metric.key, unit=metric.unit, y_label=label)
                return ChartSpec(
                    "bar", y=metric.key, x=series, unit=metric.unit, y_label=label, x_label=DIMENSIONS[series].label
                )
            return ChartSpec(
                "line",
                y=metric.key,
                x=temporal[0],
                series=series,
                unit=metric.unit,
                y_label=label,
                x_label=DIMENSIONS[temporal[0]].label,
            )
        if len(dims) == 1:
            return ChartSpec(
                "bar", y=metric.key, x=dims[0], unit=metric.unit, y_label=label, x_label=DIMENSIONS[dims[0]].label
            )
        return ChartSpec("table", y=metric.key, unit=metric.unit, y_label=label)

    numeric = [c.name for c in result.columns if c.type == "number"]
    text = [c.name for c in result.columns if c.type in ("text", "date")]
    if len(result.columns) == 1 and numeric and result.row_count == 1:
        return ChartSpec("kpi", y=numeric[0], y_label=numeric[0])
    if len(numeric) == 1 and len(text) == 1 and 0 < result.row_count <= 50:
        return ChartSpec("bar", y=numeric[0], x=text[0], y_label=numeric[0], x_label=text[0])
    return ChartSpec("table", y=numeric[0] if numeric else None)


def sanity_checks(
    intent: QueryIntent | None, window: TimeWindow | None, result: ExecutionResult, row_cap: int
) -> list[Warning]:
    warnings: list[Warning] = []
    empty = has_no_data(intent, result)
    if empty:
        warnings.append(Warning("no_rows", "No data matched this question."))
    if result.truncated:
        warnings.append(Warning("truncated", f"Result truncated to the first {row_cap} rows (server-side row cap)."))
    if window is not None and (note := coverage_note(window)):
        warnings.append(Warning("partial_coverage", note))
    metric = METRICS.get(intent.metric) if intent else None
    if metric is not None:
        col = next((i for i, c in enumerate(result.columns) if c.name == metric.key), None)
        if col is not None:
            values = [row[col] for row in result.rows]
            if not empty and any(v is None for v in values):
                warnings.append(
                    Warning(
                        "null_values",
                        f"Some {metric.label.lower()} values are undefined (n/a), "
                        "usually because a denominator was zero.",
                    )
                )
            if metric.unit == "usd" and any(isinstance(v, int | float) and v < 0 for v in values):
                warnings.append(
                    Warning(
                        "negative_values",
                        f"Some {metric.label.lower()} values are negative (refunds exceeded sales in that group).",
                    )
                )
        if metric.family == "line" and window is not None and window.end > PENDING_ORDERS_FROM:
            warnings.append(
                Warning(
                    "pending_excluded",
                    "Orders still pending (placed from Jun 16, 2026) are excluded until they complete.",
                )
            )
    return warnings


def _window_phrase(window: TimeWindow | None) -> str:
    if window is None:
        return ""
    if window.label.startswith("All available"):
        return " across all available data (Jan 2025 – Jun 2026)"
    if window.label.startswith("Last"):
        return f" over the {window.label.lower()}"
    return f" in {window.label}"


def has_no_data(intent: QueryIntent | None, result: ExecutionResult) -> bool:
    """True for no rows, or for an ungrouped aggregate that came back NULL (SUM/ratio over zero matching lines).

    Without this, "net revenue for an unknown category" would be reported as a value of "n/a" rather than as
    "nothing matched".
    """
    if result.row_count == 0:
        return True
    if intent is None or intent.dimensions or result.row_count != 1:
        return False
    names = [c.name for c in result.columns]
    return intent.metric in names and result.rows[0][names.index(intent.metric)] is None


def _filter_phrase(intent: QueryIntent | None) -> str:
    """Describe filters and call out values that do not exist, so an empty result is explained, not guessed."""
    if intent is None or not intent.filters:
        return ""
    parts: list[str] = []
    for f in intent.filters:
        label = DIMENSIONS[f.dimension].label.lower() if f.dimension in DIMENSIONS else f.dimension
        parts.append(f"{label} {', '.join(f.values)}")
        known = DIMENSION_VALUES.get(f.dimension)
        unknown = [v for v in f.values if known and v.lower() not in {k.lower() for k in known}]
        if unknown:
            parts[-1] += f" (not a known {label}; known values: {', '.join(known or ())})"
    return " for " + "; ".join(parts)


def explain(intent: QueryIntent | None, window: TimeWindow | None, result: ExecutionResult, chart: ChartSpec) -> str:
    """A short, factual narrative using only values present in ``result``."""
    metric: Metric | None = METRICS.get(intent.metric) if intent else None
    when = _window_phrase(window)
    if has_no_data(intent, result):
        subject = metric.label.lower() if metric else "this question"
        note = coverage_note(window) if window else None
        return f"No data matched {subject}{when}{_filter_phrase(intent)}." + (f" {note}" if note else "")

    names = [c.name for c in result.columns]
    if metric is None or chart.y is None or chart.y not in names:
        return (
            f"The query returned {result.row_count} row{'s' if result.row_count != 1 else ''} with columns "
            f"{', '.join(names)}." + (" Showing the first rows only." if result.truncated else "")
        )

    yi = names.index(chart.y)
    unit = metric.unit
    if chart.type == "kpi":
        return f"{metric.label}{when} was {format_value(result.rows[0][yi], unit)}."

    if chart.type == "bar" and chart.x:
        xi = names.index(chart.x)
        rows = [r for r in result.rows if r[yi] is not None]
        if not rows:
            return f"{metric.label} could not be computed for any {DIMENSIONS[chart.x].label.lower()}{when}."
        ranked = rows if intent and intent.sort else sorted(rows, key=lambda r: r[yi], reverse=True)
        lowest_first = bool(intent and intent.sort == "asc")
        word = "lowest" if lowest_first else "highest"
        lead = ranked[0]
        text = f"{lead[xi]} had the {word} {metric.label.lower()}{when} at {format_value(lead[yi], unit)}"
        others = [f"{r[xi]} ({format_value(r[yi], unit)})" for r in ranked[1:3]]
        text += (", followed by " + " and ".join(others) + ".") if others else "."
        if metric.key in ADDITIVE_METRICS and len(rows) > 1 and not result.truncated and not (intent and intent.limit):
            total = sum(r[yi] for r in rows)
            text += f" Total across {len(rows)} {PLURALS.get(chart.x, chart.x)}: {format_value(total, unit)}."
        return text

    if chart.type == "line" and chart.x:
        xi = names.index(chart.x)
        if chart.series:
            si = names.index(chart.series)
            groups: dict[Any, list[Any]] = {}
            for r in result.rows:
                if r[yi] is not None:
                    groups.setdefault(r[si], []).append(r[yi])
            if metric.key in ADDITIVE_METRICS:
                totals = sorted(((k, sum(v)) for k, v in groups.items()), key=lambda kv: kv[1], reverse=True)
                top_series, top_total = totals[0]
                return (
                    f"{metric.label} by {chart.x} and {DIMENSIONS[chart.series].label.lower()}{when}: "
                    f"{top_series} contributed the most overall ({format_value(top_total, unit)}) across "
                    f"{len(groups)} series."
                )
            return (
                f"{metric.label} by {chart.x} for {len(groups)} {DIMENSIONS[chart.series].label.lower()} series{when}."
            )
        # Period labels sort chronologically as strings; the rows themselves may be in ranking order.
        points = sorted(((r[xi], r[yi]) for r in result.rows if r[yi] is not None), key=lambda p: str(p[0]))
        if not points:
            return f"{metric.label} could not be computed{when}."
        peak = max(points, key=lambda p: p[1])
        low = min(points, key=lambda p: p[1])
        return (
            f"{metric.label} by {chart.x}{when} ranged from {format_value(low[1], unit)} ({low[0]}) to "
            f"{format_value(peak[1], unit)} ({peak[0]}) across {len(points)} periods; first "
            f"{points[0][0]} at {format_value(points[0][1], unit)}, last {points[-1][0]} at "
            f"{format_value(points[-1][1], unit)}."
        )

    return f"{metric.label}{when}: {result.row_count} rows across {', '.join(names[:-1])}."
