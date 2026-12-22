"""Typed domain models shared by planners, the compiler, the pipeline and the API.

``PlannerDecision`` is the contract every planner (deterministic fixture or live LLM) must satisfy. LLM output is
validated against it with Pydantic; anything that does not validate is treated as a recoverable planner error.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TimeGrain = Literal["day", "month", "quarter", "half", "year", "custom"]
SortDirection = Literal["desc", "asc"]


class TimeWindow(BaseModel):
    """Half-open date window ``[start, end)``."""

    model_config = ConfigDict(frozen=True)

    start: date
    end: date
    label: str = Field(max_length=80)
    grain: TimeGrain = "custom"

    @model_validator(mode="after")
    def _ordered(self) -> TimeWindow:
        if self.end <= self.start:
            raise ValueError("time window end must be after start")
        return self

    @property
    def display(self) -> str:
        """Human-readable inclusive range, e.g. 'Apr 1, 2026 – Jun 30, 2026'."""
        from datetime import timedelta

        last = self.end - timedelta(days=1)
        return f"{self.start:%b} {self.start.day}, {self.start.year} – {last:%b} {last.day}, {last.year}"


class Filter(BaseModel):
    model_config = ConfigDict(frozen=True)

    dimension: str = Field(max_length=40)
    values: list[str] = Field(min_length=1, max_length=20)


class QueryIntent(BaseModel):
    """Structured meaning of an analytics question.

    ``metric`` is either a governed metric key from the semantic registry or ``"custom"``; only custom intents may
    carry model-written SQL.
    """

    metric: str = Field(max_length=40)
    dimensions: list[str] = Field(default_factory=list, max_length=2)
    time_window: TimeWindow | None = None
    filters: list[Filter] = Field(default_factory=list, max_length=5)
    sort: SortDirection | None = None
    limit: int | None = Field(default=None, ge=1, le=100)


class ClarificationOption(BaseModel):
    label: str = Field(max_length=80)
    resolved_question: str = Field(max_length=600)


class Clarification(BaseModel):
    question: str = Field(max_length=300)
    options: list[ClarificationOption] = Field(min_length=1, max_length=5)


class PlannerDecision(BaseModel):
    """What a planner decided to do with a question."""

    action: Literal["answer", "clarify", "refuse"]
    intent: QueryIntent | None = None
    sql: str | None = Field(default=None, max_length=8000)
    clarification: Clarification | None = None
    refusal_reason: str | None = Field(default=None, max_length=400)
    assumptions: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("assumptions")
    @classmethod
    def _short_assumptions(cls, value: list[str]) -> list[str]:
        return [a[:240] for a in value]

    @model_validator(mode="after")
    def _consistent(self) -> PlannerDecision:
        if self.action == "answer":
            if self.intent is None:
                raise ValueError("answer requires an intent")
            if self.intent.metric == "custom" and not self.sql:
                raise ValueError("a custom-metric answer requires sql")
        if self.action == "clarify" and self.clarification is None:
            raise ValueError("clarify requires a clarification")
        if self.action == "refuse" and not self.refusal_reason:
            raise ValueError("refuse requires a refusal_reason")
        return self
