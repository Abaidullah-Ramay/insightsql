"""Result-set types shared by the execution adapter, presentation and the API."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ResultColumn:
    name: str
    type: str  # "number" | "text" | "date" | "boolean"


@dataclass(frozen=True)
class ExecutionResult:
    columns: list[ResultColumn]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float
    plan_cost: float
