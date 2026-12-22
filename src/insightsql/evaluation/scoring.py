"""Result-set comparison for execution accuracy.

The system's columns are not required to share names or order with the reference: a reference with ``k`` columns
matches if some ordered choice of ``k`` of the system's columns yields the same rows. Extra columns (for example a
dimension kept after a filter) are allowed; missing ones are not. Numbers compare with a small absolute tolerance so
that rounding at a different step (``ROUND(SUM)`` vs ``ROUND(AVG)``) is not scored as a wrong answer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import permutations
from typing import Any

from insightsql.evaluation.cases import MatchMode

NUMERIC_TOLERANCE = 0.011
Row = Sequence[Any]


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    reason: str


def _norm(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float | Decimal):
        return float(value)
    return str(value).strip()


def _cells_equal(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= NUMERIC_TOLERANCE
    return bool(a == b)


def _rows_equal(a: Sequence[Any], b: Sequence[Any]) -> bool:
    return len(a) == len(b) and all(_cells_equal(x, y) for x, y in zip(a, b, strict=True))


def _sort_key(row: Sequence[Any]) -> tuple[Any, ...]:
    return tuple((0, "") if v is None else (1, round(v, 2)) if isinstance(v, float) else (2, str(v)) for v in row)


def _same_rows(expected: list[list[Any]], actual: list[list[Any]], ordered: bool) -> bool:
    if len(expected) != len(actual):
        return False
    if not ordered:
        expected, actual = sorted(expected, key=_sort_key), sorted(actual, key=_sort_key)
    return all(_rows_equal(e, a) for e, a in zip(expected, actual, strict=True))


def compare(expected_rows: Sequence[Row], actual_rows: Sequence[Row], mode: MatchMode = "set") -> MatchResult:
    """Compare a system result to a reference result under ``mode``."""
    expected = [[_norm(v) for v in r] for r in expected_rows]
    actual = [[_norm(v) for v in r] for r in actual_rows]
    if mode == "top1":
        if not expected or not actual:
            return MatchResult(False, "no rows to compare")
        expected, actual = expected[:1], actual[:1]
    if not expected and not actual:
        return MatchResult(True, "both empty")
    width = len(expected[0]) if expected else 0
    actual_width = len(actual[0]) if actual else 0
    if actual_width < width:
        return MatchResult(False, f"system returned {actual_width} column(s), reference has {width}")
    for cols in permutations(range(actual_width), width):
        projected = [[row[i] for i in cols] for row in actual]
        if _same_rows(expected, projected, ordered=mode == "ordered"):
            return MatchResult(True, "rows match" + (" (top row)" if mode == "top1" else ""))
    return MatchResult(False, f"rows differ (reference {len(expected_rows)} row(s), system {len(actual_rows)} row(s))")
