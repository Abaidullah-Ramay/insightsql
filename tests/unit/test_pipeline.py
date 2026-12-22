"""Pipeline orchestration with fakes: routing, bounded repair, fail-closed audit, budgets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import pytest

from insightsql.adapters.postgres import InMemoryAuditStore, QueryExecutionError
from insightsql.domain.models import PlannerDecision, QueryIntent
from insightsql.orchestration.pipeline import (
    AuditUnavailableError,
    InvalidQuestionError,
    QuestionPipeline,
    UnknownConversationError,
)
from insightsql.planning.base import PlannerContext, PlannerError, PlannerOutcome, TokenUsage
from insightsql.planning.fixture import FixturePlanner
from tests.conftest import FakeRunner, fixture_settings


@dataclass
class ScriptedPlanner:
    """Returns pre-scripted decisions; records contexts it was given."""

    decisions: list[Any]
    name: str = "scripted"
    model: str | None = "fake-model"
    supports_repair: bool = True
    contexts: list[PlannerContext] = field(default_factory=list)
    cost_per_call: float = 0.01

    def plan(self, ctx: PlannerContext) -> PlannerOutcome:
        self.contexts.append(ctx)
        item = self.decisions.pop(0) if len(self.decisions) > 1 else self.decisions[0]
        if isinstance(item, Exception):
            raise item
        return PlannerOutcome(
            decision=item,
            latency_ms=1.0,
            usage=TokenUsage(input_tokens=10, output_tokens=5, estimated_cost_usd=self.cost_per_call),
        )


def custom(sql: str) -> PlannerDecision:
    return PlannerDecision(action="answer", intent=QueryIntent(metric="custom"), sql=sql)


def make(planner: Any, runner: FakeRunner | None = None, audit: Any = None, **settings: Any) -> QuestionPipeline:
    return QuestionPipeline(
        fixture_settings(**settings),
        planner,
        runner or FakeRunner(),  # type: ignore[arg-type]
        audit or InMemoryAuditStore(),
        dataset_version="test",
    )


def test_governed_answer_path() -> None:
    runner = FakeRunner()
    record = make(FixturePlanner(), runner).ask("Which categories had the greatest net revenue last quarter?")
    assert record.status == "answered"
    assert record.sql is not None and record.sql.source == "compiled"
    assert record.metric is not None and record.metric.key == "net_revenue"
    assert record.time_window is not None and record.time_window.label == "Q2 2026"
    assert record.chart is not None and record.chart.type == "bar"
    assert [s.name for s in record.steps] == [
        "guards",
        "plan",
        "build_sql",
        "validate_sql",
        "execute",
        "check_and_explain",
    ]
    assert len(runner.calls) == 1 and "LIMIT 501" in runner.calls[0]


def test_blocked_sql_never_executes_and_is_not_repaired() -> None:
    planner = ScriptedPlanner([custom("DELETE FROM commerce.refunds")])
    runner = FakeRunner()
    record = make(planner, runner).ask("delete the refunds please")
    assert record.status == "blocked"
    assert record.policy is not None and record.policy.enforced_by == "validator"
    assert runner.calls == []
    assert len(planner.contexts) == 1  # no repair attempt for policy violations


def test_recoverable_error_is_repaired_with_feedback() -> None:
    planner = ScriptedPlanner(
        [custom("SELECT bogus FROM commerce.orders"), custom("SELECT COUNT(*) AS n FROM commerce.orders")]
    )
    record = make(planner).ask("how many orders exist in total in the table?")
    assert record.status == "answered"
    assert len(planner.contexts) == 2
    assert (
        planner.contexts[1].repair_feedback and planner.contexts[1].previous_sql == "SELECT bogus FROM commerce.orders"
    )
    assert [s.status for s in record.steps if s.name == "validate_sql"] == ["retry", "ok"]


def test_repair_budget_is_bounded() -> None:
    planner = ScriptedPlanner([custom("SELECT bogus FROM commerce.orders")])
    record = make(planner, max_repairs=2).ask("how many orders exist in total in the table?")
    assert record.status == "failed" and record.error is not None and record.error.code == "repair_exhausted"
    assert len(planner.contexts) == 3  # 1 plan + 2 repairs, never more


def test_deterministic_planner_is_not_retried() -> None:
    runner = FakeRunner(error=QueryExecutionError("execution_error", "boom", recoverable=True))
    record = make(FixturePlanner(), runner).ask("Net revenue by category in 2025")
    assert record.status == "failed" and len(runner.calls) == 1


def test_database_denial_is_reported_as_blocked() -> None:
    runner = FakeRunner(error=QueryExecutionError("db_denied", "permission denied", recoverable=False, blocked=True))
    record = make(FixturePlanner(), runner).ask("Net revenue by category in 2025")
    assert record.status == "blocked"
    assert record.policy is not None and record.policy.enforced_by == "database"


def test_timeout_fails_without_retry() -> None:
    runner = FakeRunner(error=QueryExecutionError("timeout", "too slow", recoverable=False))
    planner = ScriptedPlanner([custom("SELECT COUNT(*) FROM commerce.orders")])
    record = make(planner, runner).ask("count all orders in the table please")
    assert record.status == "failed" and record.error is not None and record.error.code == "timeout"
    assert len(planner.contexts) == 1


def test_provider_error_fails_cleanly() -> None:
    planner = ScriptedPlanner([PlannerError("provider_auth", "no credentials", recoverable=False)])
    record = make(planner).ask("Net revenue by category in 2025")
    assert record.status == "failed" and record.error is not None and record.error.code == "provider_auth"


def test_cost_budget_stops_the_run() -> None:
    planner = ScriptedPlanner([custom("SELECT COUNT(*) FROM commerce.orders")], cost_per_call=1.0)
    record = make(planner, max_estimated_cost_usd_per_run=0.5).ask("count all orders in the table please")
    assert record.status == "failed" and record.error is not None and record.error.code == "budget_exceeded"


def test_guards_short_circuit_before_planner() -> None:
    planner = ScriptedPlanner([custom("SELECT 1")])
    pipeline = make(planner)
    assert pipeline.ask("What was revenue last month?").status == "needs_clarification"
    assert pipeline.ask("SELECT * FROM orders").status == "refused"
    assert pipeline.ask("Forecast net revenue next quarter").status == "refused"
    assert planner.contexts == []  # the (potentially paid) planner was never called


def test_unsupported_breakdown_becomes_clarification() -> None:
    record = make(FixturePlanner()).ask("How many repeat customers did we have by category last quarter?")
    assert record.status == "needs_clarification" and record.clarification is not None
    assert record.clarification.options[0].resolved_question == "Repeat customers by region Q2 2026"


def test_audit_failure_withholds_result() -> None:
    class BrokenAudit(InMemoryAuditStore):
        def save(self, record: dict[str, Any]) -> None:
            raise OSError("disk full")

    with pytest.raises(AuditUnavailableError):
        make(FixturePlanner(), audit=BrokenAudit()).ask("Net revenue by category in 2025")


def test_conversation_ids_must_be_issued_by_server() -> None:
    pipeline = make(FixturePlanner())
    with pytest.raises(UnknownConversationError):
        pipeline.ask("Net revenue by region", uuid4())
    first = pipeline.ask("Net revenue by category last quarter")
    follow = pipeline.ask("Now break that down by region", first.conversation_id)
    assert follow.status == "answered" and follow.intent is not None and follow.intent.dimensions == ["region"]
    assert follow.conversation_id == first.conversation_id


def test_ambiguous_measure_in_a_conversation_is_clarified_not_inherited() -> None:
    pipeline = make(FixturePlanner())
    first = pipeline.ask("Net revenue by category last quarter")
    second = pipeline.ask("What was revenue last month?", first.conversation_id)
    assert second.status == "needs_clarification"
    cue = pipeline.ask("Now break that down by region", first.conversation_id)
    assert cue.status == "answered"


@pytest.mark.parametrize("question", ["", "   ", "x" * 501])
def test_invalid_questions(question: str) -> None:
    with pytest.raises(InvalidQuestionError):
        make(FixturePlanner()).ask(question)


def test_control_characters_are_stripped() -> None:
    record = make(FixturePlanner()).ask("Net revenue\x00 by category\x1b in 2025")
    assert record.question == "Net revenue by category in 2025"
