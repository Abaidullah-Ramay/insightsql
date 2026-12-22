"""Resolve time expressions in questions to explicit date windows.

Relative phrases resolve against the scenario reference date (2026-07-01), never the wall clock. Vague phrases such
as "recently" are *not* guessed: they are reported so the pipeline can ask a clarifying question instead.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

from insightsql.config import DATA_COVERAGE_END_EXCLUSIVE, DATA_COVERAGE_START, SCENARIO_REFERENCE_DATE
from insightsql.domain.models import TimeWindow

MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirty": 30,
    "sixty": 60,
    "ninety": 90,
}
ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4}

VAGUE_TIME = re.compile(r"\b(recently|recent|lately|these days|nowadays|past few|last few|a while|for a bit|of late)\b")
_MONTH_NAMES = "|".join(sorted(MONTHS, key=len, reverse=True))
_NUM = r"(\d{1,3}|" + "|".join(NUMBER_WORDS) + r")"


@dataclass(frozen=True)
class TimeResolution:
    """Outcome of scanning a question for a time expression."""

    window: TimeWindow | None = None
    vague_phrase: str | None = None
    assumption: str | None = None


def _add_months(d: date, months: int) -> date:
    idx = d.year * 12 + (d.month - 1) + months
    return date(idx // 12, idx % 12 + 1, 1)


def quarter_window(year: int, quarter: int) -> TimeWindow:
    start = date(year, 3 * (quarter - 1) + 1, 1)
    return TimeWindow(start=start, end=_add_months(start, 3), label=f"Q{quarter} {year}", grain="quarter")


def month_window(year: int, month: int) -> TimeWindow:
    start = date(year, month, 1)
    return TimeWindow(
        start=start, end=_add_months(start, 1), label=f"{calendar.month_name[month]} {year}", grain="month"
    )


def year_window(year: int) -> TimeWindow:
    return TimeWindow(start=date(year, 1, 1), end=date(year + 1, 1, 1), label=str(year), grain="year")


def full_coverage_window() -> TimeWindow:
    return TimeWindow(
        start=DATA_COVERAGE_START,
        end=DATA_COVERAGE_END_EXCLUSIVE,
        label="All available data (Jan 2025 – Jun 2026)",
        grain="custom",
    )


def _num(token: str) -> int:
    return int(token) if token.isdigit() else NUMBER_WORDS[token]


def resolve_time(text: str, reference: date = SCENARIO_REFERENCE_DATE) -> TimeResolution:
    """Find the first supported time expression in ``text`` (case-insensitive)."""
    t = text.lower()
    ref_q = (reference.month - 1) // 3 + 1

    if m := VAGUE_TIME.search(t):
        return TimeResolution(vague_phrase=m.group(1))

    if m := re.search(r"\bq([1-4])\s*(?:of\s+)?(20\d\d)\b", t) or re.search(r"\b(20\d\d)\s*q([1-4])\b", t):
        a, b = m.group(1), m.group(2)
        year, quarter = (int(b), int(a)) if len(a) == 1 else (int(a), int(b))
        return TimeResolution(window=quarter_window(year, quarter))
    if m := re.search(r"\b(first|second|third|fourth|1st|2nd|3rd|4th) quarter (?:of )?(20\d\d)\b", t):
        return TimeResolution(window=quarter_window(int(m.group(2)), ORDINALS[m.group(1)]))
    if m := re.search(r"\b(?:(first|second) half (?:of )?|h([12])\s*)(20\d\d)\b", t):
        half = 1 if (m.group(1) == "first" or m.group(2) == "1") else 2
        year = int(m.group(3))
        start = date(year, 1 if half == 1 else 7, 1)
        return TimeResolution(
            window=TimeWindow(start=start, end=_add_months(start, 6), label=f"H{half} {year}", grain="half")
        )
    if m := re.search(rf"\b({_MONTH_NAMES})\.?\s+(20\d\d)\b", t):
        return TimeResolution(window=month_window(int(m.group(2)), MONTHS[m.group(1)]))

    if re.search(r"\b(last|previous|prior|past) quarter\b", t):
        y, q = (reference.year, ref_q - 1) if ref_q > 1 else (reference.year - 1, 4)
        return TimeResolution(window=quarter_window(y, q))
    if re.search(r"\b(this|current) quarter\b|\bquarter to date\b|\bqtd\b", t):
        start = date(reference.year, 3 * (ref_q - 1) + 1, 1)
        return TimeResolution(
            window=TimeWindow(
                start=start,
                end=reference + timedelta(days=1),
                label=f"Q{ref_q} {reference.year} to date",
                grain="quarter",
            )
        )
    if m := re.search(rf"\b(?:last|past|previous|trailing) {_NUM} days?\b", t):
        n = _num(m.group(1))
        return TimeResolution(
            window=TimeWindow(start=reference - timedelta(days=n), end=reference, label=f"Last {n} days", grain="day")
        )
    if m := re.search(rf"\b(?:last|past|previous|trailing) {_NUM} months?\b", t):
        n = _num(m.group(1))
        return TimeResolution(
            window=TimeWindow(
                start=_add_months(date(reference.year, reference.month, 1), -n),
                end=date(reference.year, reference.month, 1),
                label=f"Last {n} months",
                grain="month",
            )
        )
    if re.search(r"\b(last|previous|prior|past) week\b", t):
        monday = reference - timedelta(days=reference.weekday())
        return TimeResolution(
            window=TimeWindow(start=monday - timedelta(days=7), end=monday, label="Last week", grain="day")
        )
    if re.search(r"\b(last|previous|prior|past) month\b", t):
        start = _add_months(date(reference.year, reference.month, 1), -1)
        return TimeResolution(window=month_window(start.year, start.month))
    if re.search(r"\b(this|current) month\b|\bmonth to date\b|\bmtd\b", t):
        start = date(reference.year, reference.month, 1)
        return TimeResolution(
            window=TimeWindow(
                start=start,
                end=reference + timedelta(days=1),
                label=f"{calendar.month_name[reference.month]} {reference.year} to date",
                grain="month",
            )
        )
    if re.search(r"\b(last|previous|prior|past) year\b", t):
        return TimeResolution(window=year_window(reference.year - 1))
    if re.search(r"\b(this|current) year\b|\byear to date\b|\bytd\b|\bso far this year\b", t):
        return TimeResolution(
            window=TimeWindow(
                start=date(reference.year, 1, 1), end=reference, label=f"{reference.year} year to date", grain="year"
            )
        )
    if m := re.search(rf"\b(?:in|during|for|of)\s+({_MONTH_NAMES})\b(?!\s+20\d\d)", t):
        month = MONTHS[m.group(1)]
        year = reference.year if month < reference.month else reference.year - 1
        return TimeResolution(
            window=month_window(year, month),
            assumption=f"'{m.group(1).title()}' without a year was read as {month_window(year, month).label}.",
        )
    if m := re.search(r"\b(20\d\d)\b", t):
        return TimeResolution(window=year_window(int(m.group(1))))
    if re.search(r"\b(all time|all-time|overall|ever|since launch|to date|all available)\b", t):
        return TimeResolution(window=full_coverage_window())
    return TimeResolution()


def shift_window(window: TimeWindow, steps: int) -> TimeWindow:
    """Move a window by ``steps`` periods of its own grain (used by follow-ups like "the quarter before")."""
    if window.grain == "quarter" and window.end == _add_months(window.start, 3):
        start = _add_months(window.start, 3 * steps)
        return quarter_window(start.year, (start.month - 1) // 3 + 1)
    if window.grain == "month" and window.end == _add_months(window.start, 1):
        start = _add_months(window.start, steps)
        return month_window(start.year, start.month)
    if window.grain == "year" and window.end == date(window.start.year + 1, 1, 1):
        return year_window(window.start.year + steps)
    length = window.end - window.start
    return TimeWindow(
        start=window.start + length * steps,
        end=window.end + length * steps,
        label=f"{window.label} (shifted {steps:+d})",
        grain="custom",
    )


def previous_period(window: TimeWindow) -> TimeWindow:
    """The comparison period immediately before ``window`` (calendar-aligned when possible)."""
    return shift_window(window, -1)


def coverage_note(window: TimeWindow) -> str | None:
    """Explain when a window falls partly or wholly outside the data coverage."""
    if window.end <= DATA_COVERAGE_START or window.start >= DATA_COVERAGE_END_EXCLUSIVE:
        return (
            f"{window.label} is outside the available data (Jan 1, 2025 – Jun 30, 2026); "
            "an empty result means no data, not zero activity."
        )
    if window.start < DATA_COVERAGE_START or window.end > DATA_COVERAGE_END_EXCLUSIVE:
        return f"{window.label} is only partly covered by the available data (Jan 1, 2025 – Jun 30, 2026)."
    return None
