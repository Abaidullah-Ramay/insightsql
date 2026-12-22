"""Run record: the API response for a question and the payload stored in the audit trail."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from insightsql.domain.models import Clarification, QueryIntent

RunStatus = Literal["answered", "needs_clarification", "blocked", "refused", "failed"]
StepStatus = Literal["ok", "blocked", "failed", "retry", "skipped"]


class Step(BaseModel):
    name: str
    status: StepStatus
    detail: str = ""
    duration_ms: float = 0.0


class MetricInfo(BaseModel):
    key: str
    label: str
    unit: str
    definition: str


class WindowInfo(BaseModel):
    label: str
    display: str
    start: str
    end_exclusive: str


class SqlInfo(BaseModel):
    source: Literal["compiled", "model", "fixture_passthrough"]
    generated: str
    executed: str | None = None


class PolicyIssueInfo(BaseModel):
    code: str
    message: str
    recoverable: bool


class PolicyInfo(BaseModel):
    allowed: bool
    issues: list[PolicyIssueInfo] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    enforced_by: Literal["validator", "database", "none"] = "none"


class ColumnInfo(BaseModel):
    name: str
    type: str


class ResultInfo(BaseModel):
    columns: list[ColumnInfo]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float
    plan_cost: float


class ChartInfo(BaseModel):
    type: Literal["kpi", "bar", "line", "table"]
    y: str | None = None
    x: str | None = None
    series: str | None = None
    unit: str | None = None
    y_label: str | None = None
    x_label: str | None = None


class WarningInfo(BaseModel):
    code: str
    message: str


class RefusalInfo(BaseModel):
    code: str
    reason: str


class ErrorInfo(BaseModel):
    code: str
    message: str


class UsageInfo(BaseModel):
    planner_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0


class PlannerInfo(BaseModel):
    name: str
    model: str | None = None
    simulated: bool


class RunRecord(BaseModel):
    run_id: UUID
    conversation_id: UUID
    created_at: datetime
    question: str
    mode: Literal["fixture", "live"]
    planner: PlannerInfo
    dataset_version: str
    status: RunStatus = "failed"
    answer: str | None = None
    intent: QueryIntent | None = None
    metric: MetricInfo | None = None
    time_window: WindowInfo | None = None
    sql: SqlInfo | None = None
    policy: PolicyInfo | None = None
    result: ResultInfo | None = None
    chart: ChartInfo | None = None
    warnings: list[WarningInfo] = Field(default_factory=list)
    clarification: Clarification | None = None
    refusal: RefusalInfo | None = None
    error: ErrorInfo | None = None
    assumptions: list[str] = Field(default_factory=list)
    steps: list[Step] = Field(default_factory=list)
    usage: UsageInfo = Field(default_factory=UsageInfo)
    latency_ms: float = 0.0
