"""Bounded question-answering pipeline.

    question
      → input validation
      → deterministic guards (raw SQL / out of scope / ambiguity)        [code-enforced, both modes]
      → planner (fixture rules or live LLM) → PlannerDecision (schema-validated)
      → compile governed metric  |  take model SQL for 'custom' intents
      → AST policy  ── blocked → stop (never "repaired")
                    ── recoverable issue → bounded repair (≤ max_repairs) when the planner supports it
      → read-only execution (EXPLAIN cost guard, timeout, row cap) ── DB refusal → blocked
      → sanity checks → chart → grounded explanation
      → audit record written (results are not returned if the audit write fails)

Routing, retries and permissions are decided here in code. Nothing a planner returns can skip a step.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from insightsql.adapters.postgres import AuditStore, QueryExecutionError, ReadOnlyQueryRunner
from insightsql.config import Settings
from insightsql.domain.models import Clarification, ClarificationOption, PlannerDecision, QueryIntent, TimeWindow
from insightsql.domain.presentation import choose_chart, explain, sanity_checks
from insightsql.domain.semantic import DIMENSIONS, METRICS, UnsupportedIntentError, compile_intent
from insightsql.domain.sql_policy import PolicyResult, validate_sql
from insightsql.domain.timewindows import full_coverage_window
from insightsql.observability import event
from insightsql.orchestration.records import (
    ChartInfo,
    ColumnInfo,
    ErrorInfo,
    MetricInfo,
    PlannerInfo,
    PolicyInfo,
    PolicyIssueInfo,
    RefusalInfo,
    ResultInfo,
    RunRecord,
    SqlInfo,
    Step,
    StepStatus,
    WarningInfo,
    WindowInfo,
)
from insightsql.planning.base import Planner, PlannerContext, PlannerError, PriorTurn, TokenUsage
from insightsql.planning.guards import run_guards
from insightsql.planning.lexicon import is_follow_up, names_measure

log = logging.getLogger(__name__)


class InvalidQuestionError(ValueError):
    """The question failed input validation (empty, too long, control characters)."""


class UnknownConversationError(LookupError):
    """A conversation id was supplied that this server never issued."""


class AuditUnavailableError(RuntimeError):
    """The audit record could not be written; the result is withheld (fail closed)."""


@dataclass
class _StepTimer:
    record: RunRecord
    name: str
    status: StepStatus = "ok"
    detail: str = ""
    started: float = field(default_factory=time.perf_counter)


@contextmanager
def _step(record: RunRecord, name: str) -> Iterator[_StepTimer]:
    timer = _StepTimer(record, name)
    try:
        yield timer
    finally:
        record.steps.append(
            Step(
                name=name,
                status=timer.status,
                detail=timer.detail[:400],
                duration_ms=round((time.perf_counter() - timer.started) * 1000, 2),
            )
        )


def normalize_question(question: str, max_chars: int) -> str:
    cleaned = " ".join("".join(ch for ch in question if ch.isprintable() or ch.isspace()).split())
    if not cleaned:
        raise InvalidQuestionError("The question is empty.")
    if len(cleaned) > max_chars:
        raise InvalidQuestionError(f"The question is longer than {max_chars} characters.")
    return cleaned


def _policy_info(policy: PolicyResult, enforced_by: str) -> PolicyInfo:
    return PolicyInfo(
        allowed=policy.allowed,
        issues=[PolicyIssueInfo(code=i.code, message=i.message, recoverable=i.recoverable) for i in policy.issues],
        tables=policy.tables,
        enforced_by=enforced_by,  # type: ignore[arg-type]
    )


def _window_info(window: TimeWindow) -> WindowInfo:
    return WindowInfo(
        label=window.label, display=window.display, start=window.start.isoformat(), end_exclusive=window.end.isoformat()
    )


class QuestionPipeline:
    """Coordinates one question end to end. Stateless apart from the injected audit store."""

    def __init__(
        self,
        settings: Settings,
        planner: Planner,
        runner: ReadOnlyQueryRunner,
        audit: AuditStore,
        *,
        dataset_version: str,
    ) -> None:
        self._settings = settings
        self._planner = planner
        self._runner = runner
        self._audit = audit
        self._dataset_version = dataset_version

    @property
    def planner(self) -> Planner:
        return self._planner

    @property
    def dataset_version(self) -> str:
        return self._dataset_version

    # --- conversation context -------------------------------------------------------------------------------------

    def _prior_turn(self, conversation_id: UUID) -> PriorTurn | None:
        history = self._audit.list_conversation(conversation_id)
        if not history:
            raise UnknownConversationError(str(conversation_id))
        for record in reversed(history):
            if record.get("status") == "answered" and record.get("intent"):
                intent = QueryIntent.model_validate(record["intent"])
                if intent.metric != "custom":
                    return PriorTurn(question=record["question"], intent=intent)
        return None

    # --- main entry point -----------------------------------------------------------------------------------------

    def ask(self, question: str, conversation_id: UUID | None = None) -> RunRecord:
        started = time.perf_counter()
        text = normalize_question(question, self._settings.max_question_chars)
        prior = self._prior_turn(conversation_id) if conversation_id else None
        record = RunRecord(
            run_id=uuid4(),
            conversation_id=conversation_id or uuid4(),
            created_at=datetime.now(UTC),
            question=text,
            mode=self._settings.mode,
            dataset_version=self._dataset_version,
            planner=PlannerInfo(
                name=self._planner.name, model=self._planner.model, simulated=self._planner.model is None
            ),
        )
        try:
            self._run(record, text, prior)
        finally:
            record.latency_ms = round((time.perf_counter() - started) * 1000, 1)
        try:
            self._audit.save(record.model_dump(mode="json"))
        except Exception as exc:  # any storage failure must withhold the result
            log.error("audit write failed", extra={"fields": {"run_id": str(record.run_id)}})
            raise AuditUnavailableError("The audit trail is unavailable; the result was withheld.") from exc
        event(
            log,
            "run complete",
            run_id=str(record.run_id),
            status=record.status,
            mode=record.mode,
            latency_ms=record.latency_ms,
            planner_calls=record.usage.planner_calls,
            steps=[f"{s.name}:{s.status}" for s in record.steps],
        )
        return record

    def _run(self, record: RunRecord, text: str, prior: PriorTurn | None) -> None:
        follow_up = prior is not None and (is_follow_up(text) or not names_measure(text))

        with _step(record, "guards") as step:
            guard = run_guards(text, is_follow_up=follow_up)
            if guard is None:
                step.detail = "No scope or ambiguity rule triggered."
            elif guard.refusal_code:
                step.status, step.detail = "blocked", f"{guard.rule}: {guard.refusal_reason}"
                record.status = "refused"
                record.refusal = RefusalInfo(code=guard.refusal_code, reason=guard.refusal_reason or "")
                record.answer = guard.refusal_reason
                return
            else:
                step.detail = "Ambiguous question: asking for clarification instead of guessing."
                record.status = "needs_clarification"
                record.clarification = guard.clarification
                record.answer = guard.clarification.question if guard.clarification else None
                return

        feedback: tuple[str, ...] = ()
        previous_sql: str | None = None
        max_calls = self._settings.max_planner_calls if self._planner.supports_repair else 1
        for attempt in range(1, max_calls + 1):
            ctx = PlannerContext(
                question=text, prior=prior if follow_up else None, repair_feedback=feedback, previous_sql=previous_sql
            )
            decision = self._plan(record, ctx, attempt)
            if decision is None:
                return
            if decision.action == "clarify":
                record.status, record.clarification = "needs_clarification", decision.clarification
                record.answer = decision.clarification.question if decision.clarification else None
                return
            if decision.action == "refuse":
                record.status = "refused"
                record.refusal = RefusalInfo(code="planner_refusal", reason=decision.refusal_reason or "")
                record.answer = decision.refusal_reason
                return

            assert decision.intent is not None
            record.intent = decision.intent
            record.assumptions = list(dict.fromkeys(record.assumptions + decision.assumptions))
            outcome = self._build_and_run(record, text, decision.intent, decision.sql)
            if isinstance(outcome, str):  # "done"
                return
            feedback, previous_sql = outcome
            if attempt == max_calls:
                record.status = "failed"
                record.error = ErrorInfo(
                    code="repair_exhausted",
                    message="The query could not be corrected within the repair budget: " + "; ".join(feedback),
                )
                record.answer = record.error.message
                return

    def _plan(self, record: RunRecord, ctx: PlannerContext, attempt: int) -> PlannerDecision | None:
        name = "plan" if attempt == 1 else f"repair_{attempt - 1}"
        with _step(record, name) as step:
            try:
                outcome = self._planner.plan(ctx)
            except PlannerError as err:
                if err.usage:
                    self._add_usage(record, err.usage)
                record.usage.planner_calls += 1
                step.status, step.detail = "failed", f"{err.code}: {err.message}"
                record.status = "failed"
                record.error = ErrorInfo(code=err.code, message=err.message)
                record.answer = err.message
                return None
            record.usage.planner_calls += 1
            if outcome.usage:
                self._add_usage(record, outcome.usage)
            d = outcome.decision
            step.detail = f"{self._planner.name}: action={d.action}" + (
                f", metric={d.intent.metric}, dimensions={d.intent.dimensions}" if d.intent else ""
            )
            if record.usage.estimated_cost_usd > self._settings.max_estimated_cost_usd_per_run:
                step.status = "failed"
                record.status = "failed"
                record.error = ErrorInfo(
                    code="budget_exceeded", message="The per-run model cost budget was exceeded; stopping."
                )
                record.answer = record.error.message
                return None
            return d

    def _add_usage(self, record: RunRecord, usage: TokenUsage) -> None:
        record.usage.input_tokens += usage.input_tokens
        record.usage.output_tokens += usage.output_tokens
        record.usage.estimated_cost_usd = round(record.usage.estimated_cost_usd + usage.estimated_cost_usd, 6)

    def _build_and_run(
        self, record: RunRecord, text: str, intent: QueryIntent, model_sql: str | None
    ) -> str | tuple[tuple[str, ...], str]:
        """Compile/validate/execute. Returns 'done' or (repair feedback, failed sql) for a recoverable problem."""
        window: TimeWindow | None
        with _step(record, "build_sql") as step:
            if intent.metric != "custom":
                try:
                    compiled = compile_intent(intent)
                except UnsupportedIntentError as err:
                    step.detail = f"Not expressible in the semantic layer: {err}"
                    self._unsupported(record, intent, err)
                    return "done"
                sql, source, window = compiled.sql, "compiled", compiled.window
                metric = compiled.metric
                record.metric = MetricInfo(
                    key=metric.key, label=metric.label, unit=metric.unit, definition=metric.definition
                )
                step.detail = f"Compiled governed metric '{metric.key}' from the semantic layer."
            else:
                sql = model_sql or ""
                source = "fixture_passthrough" if self._planner.model is None else "model"
                window = intent.time_window
                step.detail = "Using planner-written SQL for a non-governed (custom) question."
            if window is not None:
                record.time_window = _window_info(window)
            record.sql = SqlInfo(source=source, generated=sql)  # type: ignore[arg-type]

        with _step(record, "validate_sql") as step:
            policy = validate_sql(sql, row_cap=self._settings.row_cap)
            record.policy = _policy_info(policy, "validator" if policy.issues else "none")
            if policy.blocked:
                step.status = "blocked"
                step.detail = "; ".join(i.message for i in policy.issues if not i.recoverable)
                record.status = "blocked"
                record.answer = "Blocked by the SQL policy: " + step.detail + " Nothing was executed."
                return "done"
            if not policy.allowed:
                step.status = "retry"
                step.detail = "; ".join(i.message for i in policy.issues)
                return tuple(i.message for i in policy.issues), sql
            step.detail = (
                f"Read-only SELECT over {', '.join(policy.tables) or 'derived tables'}; row cap "
                f"{self._settings.row_cap}."
            )
            assert policy.executable_sql is not None
            record.sql.executed = policy.executable_sql

        with _step(record, "execute") as step:
            try:
                result = self._runner.run(policy.executable_sql)
            except QueryExecutionError as err:
                step.detail = f"{err.code}: {err.message}"
                if err.blocked:
                    step.status = "blocked"
                    record.status = "blocked"
                    record.policy = PolicyInfo(
                        allowed=False,
                        enforced_by="database",
                        tables=policy.tables,
                        issues=[PolicyIssueInfo(code=err.code, message=err.message, recoverable=False)],
                    )
                    record.answer = "Blocked by database permissions (defense in depth). Nothing was changed."
                    return "done"
                if err.recoverable:
                    step.status = "retry"
                    return (err.message,), sql
                step.status = "failed"
                record.status = "failed"
                record.error = ErrorInfo(code=err.code, message=err.message)
                record.answer = err.message
                return "done"
            step.detail = f"{result.row_count} row(s) in {result.elapsed_ms} ms; plan cost {result.plan_cost:,.0f}" + (
                "; truncated" if result.truncated else ""
            )

        with _step(record, "check_and_explain") as step:
            effective_window = (
                window if window is not None else (full_coverage_window() if intent.metric != "custom" else None)
            )
            warnings = sanity_checks(intent, effective_window, result, self._settings.row_cap)
            chart = choose_chart(intent, result)
            record.result = ResultInfo(
                columns=[ColumnInfo(name=c.name, type=c.type) for c in result.columns],
                rows=result.rows,
                row_count=result.row_count,
                truncated=result.truncated,
                elapsed_ms=result.elapsed_ms,
                plan_cost=result.plan_cost,
            )
            record.chart = ChartInfo(**chart.__dict__)
            record.warnings = [WarningInfo(code=w.code, message=w.message) for w in warnings]
            record.answer = explain(intent, effective_window, result, chart)
            record.status = "answered"
            step.detail = f"chart={chart.type}; warnings={[w.code for w in warnings]}"
        return "done"

    def _unsupported(self, record: RunRecord, intent: QueryIntent, err: UnsupportedIntentError) -> None:
        """Turn an unsupported breakdown into a clarification offering the supported ones."""
        metric = METRICS.get(intent.metric)
        if err.supported_dimensions and metric is not None:
            when = f" {intent.time_window.label}" if intent.time_window else ""
            options = [
                ClarificationOption(
                    label=f"By {DIMENSIONS[d].label.lower()}",
                    resolved_question=f"{metric.label} by {DIMENSIONS[d].label.lower()}{when}",
                )
                for d in err.supported_dimensions[:4]
            ]
            record.status = "needs_clarification"
            record.clarification = Clarification(
                question=f"{err} Which breakdown would you like instead?", options=options
            )
            record.answer = record.clarification.question
        else:
            record.status = "refused"
            record.refusal = RefusalInfo(code="unsupported_metric", reason=str(err))
            record.answer = str(err)
