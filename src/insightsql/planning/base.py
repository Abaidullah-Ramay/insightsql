"""Planner contract shared by the deterministic fixture planner and the live LLM planner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from insightsql.domain.models import PlannerDecision, QueryIntent


@dataclass(frozen=True)
class PriorTurn:
    """The last *answered* turn of the conversation — the only context a follow-up may use."""

    question: str
    intent: QueryIntent


@dataclass(frozen=True)
class PlannerContext:
    question: str
    prior: PriorTurn | None = None
    # Populated on repair attempts: what was wrong with the previous candidate.
    repair_feedback: tuple[str, ...] = ()
    previous_sql: str | None = None


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float


@dataclass(frozen=True)
class PlannerOutcome:
    decision: PlannerDecision
    latency_ms: float
    usage: TokenUsage | None = None
    notes: list[str] = field(default_factory=list)


class PlannerError(Exception):
    """The planner could not produce a valid decision (invalid output, provider error, budget exceeded)."""

    def __init__(self, code: str, message: str, *, recoverable: bool, usage: TokenUsage | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.recoverable = recoverable
        self.usage = usage


class Planner(Protocol):
    name: str
    model: str | None  # None means simulated (no language model)
    # Whether re-planning with error feedback can change the outcome. A deterministic planner would repeat itself.
    supports_repair: bool

    def plan(self, ctx: PlannerContext) -> PlannerOutcome: ...
