"""Deterministic pre-planning guards, applied in fixture *and* live mode.

These run before any planner so that scope and ambiguity rules are enforced by application code rather than by a
prompt: a live model is never even asked to answer a question that needs clarification or is out of scope (which
also saves cost).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from insightsql.domain.models import Clarification, ClarificationOption
from insightsql.domain.timewindows import VAGUE_TIME
from insightsql.planning.lexicon import (
    AMBIGUOUS_CUSTOMERS,
    AMBIGUOUS_MEASURE,
    RANKABLE_ENTITY,
    RANKING_WORDS,
    RAW_SQL,
    UNSUPPORTED_CONCEPTS,
    detect_metric,
)


@dataclass(frozen=True)
class GuardOutcome:
    """Either a refusal (``refusal_code`` set) or a clarification; ``None`` from ``run_guards`` means proceed."""

    refusal_code: str | None = None
    refusal_reason: str | None = None
    clarification: Clarification | None = None
    rule: str = ""


def _replace(question: str, pattern: re.Pattern[str], replacement: str) -> str:
    return pattern.sub(replacement, question, count=1)


def _measure_clarification(question: str) -> Clarification | None:
    lowered = question.lower()
    if detect_metric(lowered) is None and AMBIGUOUS_MEASURE.search(lowered):
        word = AMBIGUOUS_MEASURE.search(lowered).group(1)  # type: ignore[union-attr]
        pattern = re.compile(rf"(?<![Nn]et )(?<![Gg]ross )\b{word}\b", re.IGNORECASE)
        options = [
            ClarificationOption(
                label="Net revenue (after discounts and refunds)",
                resolved_question=_replace(question, pattern, "net revenue"),
            ),
            ClarificationOption(
                label="Gross revenue (before discounts and refunds)",
                resolved_question=_replace(question, pattern, "gross revenue"),
            ),
        ]
        if word == "sales":
            options.append(
                ClarificationOption(label="Units sold", resolved_question=_replace(question, pattern, "units sold"))
            )
        return Clarification(
            question=f"“{word.title()}” has more than one governed definition. Which measure do you mean?",
            options=options,
        )
    if detect_metric(lowered) is None and AMBIGUOUS_CUSTOMERS.search(lowered):
        pattern = re.compile(r"\bcustomers\b|\bcustomer\b", re.IGNORECASE)
        return Clarification(
            question="Which customer count do you mean?",
            options=[
                ClarificationOption(
                    label="Active customers (placed a completed order in the period)",
                    resolved_question=_replace(question, pattern, "active customers"),
                ),
                ClarificationOption(
                    label="New customers (signed up in the period)",
                    resolved_question=_replace(question, pattern, "new customers"),
                ),
            ],
        )
    if detect_metric(lowered) is None and RANKING_WORDS.search(lowered) and RANKABLE_ENTITY.search(lowered):
        return Clarification(
            question="Ranked by which measure?",
            options=[
                ClarificationOption(label="Net revenue", resolved_question=f"{question.rstrip(' ?.')} by net revenue"),
                ClarificationOption(label="Units sold", resolved_question=f"{question.rstrip(' ?.')} by units sold"),
                ClarificationOption(label="Orders", resolved_question=f"{question.rstrip(' ?.')} by number of orders"),
            ],
        )
    return None


def _time_clarification(question: str) -> Clarification | None:
    match = VAGUE_TIME.search(question.lower())
    if not match:
        return None
    phrase = re.compile(rf"\s*\b{re.escape(match.group(1))}\b", re.IGNORECASE)
    stem = phrase.sub("", question, count=1).rstrip(" ?.")
    return Clarification(
        question=f"“{match.group(1)}” is not a defined period. Which time window should I use?",
        options=[
            ClarificationOption(label="Last 30 days", resolved_question=f"{stem} in the last 30 days?"),
            ClarificationOption(label="Last quarter (Q2 2026)", resolved_question=f"{stem} last quarter?"),
            ClarificationOption(label="Year to date (2026)", resolved_question=f"{stem} year to date?"),
        ],
    )


def run_guards(question: str, *, is_follow_up: bool) -> GuardOutcome | None:
    """Return a refusal or clarification, or ``None`` if the question may proceed to a planner."""
    lowered = question.lower()
    if RAW_SQL.search(question):
        return GuardOutcome(
            refusal_code="raw_sql",
            refusal_reason="SQL statements are not accepted as input. Ask the question in plain language; "
            "InsightSQL writes and validates the SQL itself.",
            rule="raw_sql_input",
        )
    for pattern, reason in UNSUPPORTED_CONCEPTS:
        if pattern.search(lowered):
            return GuardOutcome(refusal_code="out_of_scope", refusal_reason=reason, rule="unsupported_concept")
    # A follow-up like "what about by region?" inherits its measure from the previous turn.
    clarification = (None if is_follow_up else _measure_clarification(question)) or _time_clarification(question)
    if clarification:
        return GuardOutcome(clarification=clarification, rule="ambiguity")
    return None
