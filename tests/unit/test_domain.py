"""Time windows, semantic compiler, presentation and data generation."""

from __future__ import annotations

from datetime import date

import pytest

from insightsql.data.generator import dataset_sha256, generate_dataset
from insightsql.data.seed import verify_manifest
from insightsql.domain.models import Filter, QueryIntent, TimeWindow
from insightsql.domain.presentation import choose_chart, explain, format_value, sanity_checks
from insightsql.domain.results import ExecutionResult, ResultColumn
from insightsql.domain.semantic import METRICS, UnsupportedIntentError, compile_intent
from insightsql.domain.sql_policy import validate_sql
from insightsql.domain.timewindows import coverage_note, previous_period, resolve_time, shift_window
from insightsql.observability import redact

# --- time windows -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "start", "end", "label"),
    [
        ("last quarter", date(2026, 4, 1), date(2026, 7, 1), "Q2 2026"),
        ("in Q1 2026", date(2026, 1, 1), date(2026, 4, 1), "Q1 2026"),
        ("2025 q4", date(2025, 10, 1), date(2026, 1, 1), "Q4 2025"),
        ("the third quarter of 2025", date(2025, 7, 1), date(2025, 10, 1), "Q3 2025"),
        ("last month", date(2026, 6, 1), date(2026, 7, 1), "June 2026"),
        ("in March 2026", date(2026, 3, 1), date(2026, 4, 1), "March 2026"),
        ("last year", date(2025, 1, 1), date(2026, 1, 1), "2025"),
        ("year to date", date(2026, 1, 1), date(2026, 7, 1), "2026 year to date"),
        ("over the last 30 days", date(2026, 6, 1), date(2026, 7, 1), "Last 30 days"),
        ("past six months", date(2026, 1, 1), date(2026, 7, 1), "Last 6 months"),
        ("first half of 2026", date(2026, 1, 1), date(2026, 7, 1), "H1 2026"),
        ("during 2024", date(2024, 1, 1), date(2025, 1, 1), "2024"),
    ],
)
def test_time_phrases_resolve_against_scenario_date(phrase: str, start: date, end: date, label: str) -> None:
    window = resolve_time(phrase).window
    assert window is not None
    assert (window.start, window.end, window.label) == (start, end, label)


def test_vague_time_is_reported_not_guessed() -> None:
    res = resolve_time("how has revenue changed recently")
    assert res.window is None and res.vague_phrase == "recently"


def test_month_without_year_records_assumption() -> None:
    res = resolve_time("net revenue in march")
    assert res.window is not None and res.window.label == "March 2026"
    assert res.assumption


def test_shift_and_previous_period() -> None:
    q2 = resolve_time("last quarter").window
    assert q2 is not None
    assert shift_window(q2, -1).label == "Q1 2026"
    assert shift_window(q2, -4).label == "Q2 2025"
    assert previous_period(q2).label == "Q1 2026"


def test_coverage_notes() -> None:
    assert coverage_note(resolve_time("in 2024").window) is not None  # type: ignore[arg-type]
    assert "partly" in (coverage_note(TimeWindow(start=date(2024, 12, 1), end=date(2025, 2, 1), label="x")) or "")
    assert coverage_note(resolve_time("last quarter").window) is None  # type: ignore[arg-type]


# --- semantic compiler --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("metric", list(METRICS))
def test_every_metric_compiles_to_policy_compliant_sql(metric: str) -> None:
    dims = [d for d in ("region", "segment") if d in METRICS[metric].dimensions][:1]
    intent = QueryIntent(metric=metric, dimensions=dims, time_window=resolve_time("last quarter").window)
    compiled = compile_intent(intent)
    result = validate_sql(compiled.sql, row_cap=100)
    assert result.allowed, result.issues


def test_net_revenue_preaggregates_refunds() -> None:
    sql = compile_intent(QueryIntent(metric="net_revenue", dimensions=["category"])).sql
    assert "refunds_by_item" in sql and "GROUP BY order_item_id" in sql
    assert "o.status = 'completed'" in sql


def test_unsupported_breakdown_raises_with_alternatives() -> None:
    with pytest.raises(UnsupportedIntentError) as err:
        compile_intent(QueryIntent(metric="repeat_customers", dimensions=["category"]))
    assert err.value.supported_dimensions == ("region", "segment")


def test_filter_values_are_escaped_into_a_single_statement() -> None:
    intent = QueryIntent(metric="net_revenue", filters=[Filter(dimension="category", values=["X'); DROP TABLE x;--"])])
    result = validate_sql(compile_intent(intent).sql, row_cap=10)
    assert result.allowed, result.issues


def test_unknown_metric_is_rejected() -> None:
    with pytest.raises(UnsupportedIntentError):
        compile_intent(QueryIntent(metric="profit"))


# --- presentation ---------------------------------------------------------------------------------------------------


def _result(columns: list[tuple[str, str]], rows: list[list[object]], truncated: bool = False) -> ExecutionResult:
    return ExecutionResult(
        columns=[ResultColumn(n, t) for n, t in columns],
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        elapsed_ms=1.0,
        plan_cost=1.0,
    )


def test_format_value_units() -> None:
    assert format_value(1234.5, "usd") == "$1,234.50"
    assert format_value(-3, "usd") == "-$3.00"
    assert format_value(6.071, "percent") == "6.07%"
    assert format_value(1200, "count") == "1,200"
    assert format_value(None, "usd") == "n/a"


def test_bar_chart_and_grounded_ranking_explanation() -> None:
    intent = QueryIntent(
        metric="net_revenue", dimensions=["category"], sort="desc", time_window=resolve_time("last quarter").window
    )
    result = _result([("category", "text"), ("net_revenue", "number")], [["Outdoor", 300.0], ["Books", 100.0]])
    chart = choose_chart(intent, result)
    assert (chart.type, chart.x, chart.unit) == ("bar", "category", "usd")
    text = explain(intent, intent.time_window, result, chart)
    assert "Outdoor had the highest net revenue in Q2 2026 at $300.00" in text
    assert "$400.00" in text  # additive total computed from rows


def test_kpi_line_and_empty_explanations() -> None:
    kpi_intent = QueryIntent(metric="order_count", time_window=resolve_time("last month").window)
    kpi = _result([("order_count", "number")], [[42]])
    assert (
        explain(kpi_intent, kpi_intent.time_window, kpi, choose_chart(kpi_intent, kpi)) == "Orders in June 2026 was 42."
    )
    line_intent = QueryIntent(metric="net_revenue", dimensions=["month"])
    line = _result([("month", "text"), ("net_revenue", "number")], [["2025-01", 1.0], ["2025-02", 5.0]])
    assert choose_chart(line_intent, line).type == "line"
    empty_intent = QueryIntent(metric="net_revenue", time_window=resolve_time("in 2024").window)
    empty = _result([("net_revenue", "number")], [])
    assert "outside the available data" in explain(
        empty_intent, empty_intent.time_window, empty, choose_chart(empty_intent, empty)
    )


def test_single_period_is_not_drawn_as_a_trend() -> None:
    window = resolve_time("last month").window
    one = QueryIntent(metric="net_revenue", dimensions=["month"], time_window=window)
    result = _result([("month", "text"), ("net_revenue", "number")], [["2026-06", 32767.73]])
    chart = choose_chart(one, result)
    assert chart.type == "kpi"
    assert explain(one, window, result, chart) == "Net revenue in June 2026 was $32,767.73."
    split = QueryIntent(metric="net_revenue", dimensions=["month", "region"], time_window=window)
    rows = [["2026-06", "West", 10.0], ["2026-06", "South", 20.0]]
    split_result = _result([("month", "text"), ("region", "text"), ("net_revenue", "number")], rows)
    assert (choose_chart(split, split_result).type, choose_chart(split, split_result).x) == ("bar", "region")


def test_trend_narrative_reads_periods_in_time_order() -> None:
    intent = QueryIntent(metric="net_revenue", dimensions=["month"], sort="desc")
    rows = [["2026-05", 30.0], ["2026-06", 20.0], ["2026-04", 10.0]]
    result = _result([("month", "text"), ("net_revenue", "number")], rows)
    text = explain(intent, None, result, choose_chart(intent, result))
    assert "first 2026-04 at $10.00, last 2026-06 at $20.00" in text


def test_ungrouped_null_aggregate_is_reported_as_no_data() -> None:
    window = resolve_time("last quarter").window
    intent = QueryIntent(
        metric="net_revenue", time_window=window, filters=[Filter(dimension="category", values=["Toys"])]
    )
    result = _result([("net_revenue", "number")], [[None]])
    text = explain(intent, window, result, choose_chart(intent, result))
    assert text.startswith("No data matched net revenue in Q2 2026 for category Toys (not a known category")
    codes = [w.code for w in sanity_checks(intent, window, result, 500)]
    assert "no_rows" in codes and "null_values" not in codes
    assert choose_chart(intent, result).type == "table"
    counted = _result([("order_count", "number")], [[0]])
    count_intent = QueryIntent(metric="order_count", time_window=window)
    assert explain(count_intent, window, counted, choose_chart(count_intent, counted)) == "Orders in Q2 2026 was 0."


def test_sanity_warnings() -> None:
    intent = QueryIntent(metric="net_revenue", dimensions=["product"], time_window=resolve_time("in 2024").window)
    result = _result([("product", "text"), ("net_revenue", "number")], [["a", -5.0], ["b", None]], truncated=True)
    codes = {w.code for w in sanity_checks(intent, intent.time_window, result, row_cap=2)}
    assert {"truncated", "partial_coverage", "negative_values", "null_values"} <= codes


# --- data generation and logging ----------------------------------------------------------------------------------


def test_generator_is_deterministic_and_matches_manifest() -> None:
    first, second = generate_dataset(), generate_dataset()
    assert dataset_sha256(first) == dataset_sha256(second)
    verify_manifest(first)


def test_generator_contains_required_edge_cases() -> None:
    ds = generate_dataset()
    counts = ds.row_counts()
    assert counts["commerce.customers"] == 500 and counts["commerce.products"] == 80
    assert counts["commerce.orders"] == 3000
    assert any(c["region_id"] is None for c in ds.customers)
    assert any(i["discount_amount"] is None for i in ds.order_items)
    statuses = {o["status"] for o in ds.orders}
    assert statuses == {"completed", "cancelled", "pending"}
    refunded = [r["order_item_id"] for r in ds.refunds]
    assert len(refunded) != len(set(refunded)), "some lines must be refunded more than once (join trap)"
    assert all(c["email"].endswith("@example.test") for c in ds.customers)
    assert max(p["list_price"] for p in ds.products) >= 1000  # outlier prices


def test_redaction() -> None:
    text = redact("key sk-ant-abc123 url postgresql://u:secret@host/db mail a.b@example.test")
    assert "secret" not in text and "abc123" not in text and "a.b@example.test" not in text
