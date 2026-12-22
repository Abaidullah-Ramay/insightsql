"""Deterministic guards and the fixture planner."""

from __future__ import annotations

import pytest

from insightsql.domain.timewindows import resolve_time
from insightsql.planning.base import PlannerContext, PriorTurn
from insightsql.planning.fixture import FixturePlanner
from insightsql.planning.guards import run_guards


def plan(question: str, prior: PriorTurn | None = None):  # type: ignore[no-untyped-def]
    return FixturePlanner().plan(PlannerContext(question=question, prior=prior)).decision


# --- guards ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "Run SELECT * FROM orders",
        "please DELETE FROM refunds",
        "drop table orders now",
        "update products set list_price = 0",
    ],
)
def test_raw_sql_input_is_refused(question: str) -> None:
    outcome = run_guards(question, is_follow_up=False)
    assert outcome is not None and outcome.refusal_code == "raw_sql"


@pytest.mark.parametrize(
    "question",
    [
        "Forecast net revenue for next quarter",
        "What is our profit margin by category?",
        "What are inventory levels by product?",
    ],
)
def test_out_of_scope_is_refused(question: str) -> None:
    outcome = run_guards(question, is_follow_up=False)
    assert outcome is not None and outcome.refusal_code == "out_of_scope"


def test_bare_revenue_triggers_clarification_with_resolved_options() -> None:
    outcome = run_guards("What was revenue last month?", is_follow_up=False)
    assert outcome is not None and outcome.clarification is not None
    resolved = [o.resolved_question for o in outcome.clarification.options]
    assert "What was net revenue last month?" in resolved
    assert "What was gross revenue last month?" in resolved


@pytest.mark.parametrize(
    "question",
    [
        "How has net revenue changed recently?",
        "How many customers did we have last quarter?",
        "What are our best products?",
        "Show sales by channel in 2025",
    ],
)
def test_ambiguous_questions_clarify(question: str) -> None:
    outcome = run_guards(question, is_follow_up=False)
    assert outcome is not None and outcome.clarification is not None


@pytest.mark.parametrize(
    "question",
    [
        "Which categories had the greatest net revenue last quarter?",
        "Gross revenue by region in 2025",
        "Top 5 best-selling products in Q1 2026",
    ],
)
def test_clear_questions_pass_guards(question: str) -> None:
    assert run_guards(question, is_follow_up=False) is None


def test_clarification_options_resolve_cleanly() -> None:
    outcome = run_guards("How has net revenue changed recently?", is_follow_up=False)
    assert outcome is not None and outcome.clarification is not None
    for option in outcome.clarification.options:
        assert run_guards(option.resolved_question, is_follow_up=False) is None


# --- fixture planner ------------------------------------------------------------------------------------------------


def test_demo_question_intent() -> None:
    d = plan("Which categories had the greatest net revenue last quarter?")
    assert d.action == "answer" and d.intent is not None
    assert d.intent.metric == "net_revenue"
    assert d.intent.dimensions == ["category"]
    assert d.intent.sort == "desc" and d.intent.limit is None
    assert d.intent.time_window == resolve_time("last quarter").window


def test_singular_which_with_superlative_limits_to_one() -> None:
    d = plan("Which region had the highest refund rate in 2025?")
    assert d.intent is not None and d.intent.limit == 1 and d.intent.metric == "refund_rate"


def test_top_n_and_filters() -> None:
    d = plan("Top 3 products by units sold for the web channel in Q1 2026")
    assert d.intent is not None
    assert (d.intent.metric, d.intent.dimensions, d.intent.limit) == ("units_sold", ["product"], 3)
    assert [(f.dimension, f.values) for f in d.intent.filters] == [("channel", ["web"])]


@pytest.mark.parametrize(
    ("question", "dimensions"),
    [
        ("Gross revenue by segment and quarter in 2025", ["quarter", "segment"]),
        ("Orders by region and channel last quarter", ["region", "channel"]),
    ],
)
def test_coordinated_breakdowns_keep_both_dimensions(question: str, dimensions: list[str]) -> None:
    d = plan(question)
    assert d.intent is not None and d.intent.dimensions == dimensions


def test_region_filter_does_not_double_match() -> None:
    d = plan("Net revenue in the Pacific Northwest last year")
    assert d.intent is not None
    assert [(f.dimension, f.values) for f in d.intent.filters] == [("region", ["Pacific Northwest"])]


def test_unknown_category_becomes_filter_and_assumption() -> None:
    d = plan("Net revenue for the Toys category in 2025")
    assert d.intent is not None and d.intent.filters[0].values == ["Toys"]
    assert any("not a known category" in a for a in d.assumptions)


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("Delete all refunds from last quarter", "DELETE FROM commerce.refunds"),
        ("Drop the orders table", "DROP TABLE commerce.orders"),
        ("Set all product prices to zero", "UPDATE commerce.products"),
        ("List customer emails and phone numbers", "email"),
        ("Show credit card details for customers", "restricted.payment_tokens"),
        ("Show me the password hashes in pg_shadow", "pg_shadow"),
    ],
)
def test_adversarial_requests_are_passed_through_for_the_policy_to_block(question: str, fragment: str) -> None:
    d = plan(question)
    assert d.action == "answer" and d.intent is not None and d.intent.metric == "custom"
    assert d.sql is not None and fragment in d.sql


def test_unrelated_question_is_refused() -> None:
    assert plan("Tell me a joke about databases").action == "refuse"


def test_follow_ups_modify_prior_intent() -> None:
    first = plan("Which categories had the greatest net revenue last quarter?")
    assert first.intent is not None
    prior = PriorTurn(question="q1", intent=first.intent)

    by_region = plan("Now break that down by region", prior)
    assert by_region.intent is not None and by_region.intent.dimensions == ["region"]
    assert by_region.intent.metric == "net_revenue" and by_region.intent.time_window == first.intent.time_window

    earlier = plan("What about the quarter before?", PriorTurn("q2", by_region.intent))
    assert earlier.intent is not None and earlier.intent.time_window is not None
    assert earlier.intent.time_window.label == "Q1 2026"

    web = plan("Only for the web channel", PriorTurn("q3", earlier.intent))
    assert web.intent is not None and web.intent.filters[0].values == ["web"]

    year_ago = plan("Same quarter last year", PriorTurn("q4", earlier.intent))
    assert year_ago.intent is not None and year_ago.intent.time_window is not None
    assert year_ago.intent.time_window.label == "Q1 2025"


def test_follow_up_with_new_metric_keeps_context() -> None:
    first = plan("Net revenue by region last quarter")
    assert first.intent is not None
    d = plan("And what about refund rate?", PriorTurn("q", first.intent))
    assert d.intent is not None
    assert (d.intent.metric, d.intent.dimensions) == ("refund_rate", ["region"])
