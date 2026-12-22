"""Vocabulary shared by the deterministic guards and the fixture planner.

Order matters: more specific phrases are listed before the general ones they contain (e.g. "refund rate" before
"refunds", "average order value" before "orders").
"""

from __future__ import annotations

import re

METRIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(pattern))
    for key, pattern in (
        ("churn_proxy_rate", r"\bchurn(ed|ing| rate| proxy)?\b|\blapsed customers\b"),
        (
            "repeat_customers",
            r"\b(repeat|returning)\s+(customers|buyers|shoppers|purchasers)\b"
            r"|\bcustomers?\s+(who|that)\s+(ordered|bought|purchased)\s+(more than once|again|twice)",
        ),
        ("new_customers", r"\bnew (customers|signups|sign-ups|accounts)\b|\bsign[- ]?ups?\b|\bsigned up\b"),
        (
            "active_customers",
            r"\b(active|unique|distinct|purchasing) (customers|buyers)\b"
            r"|\b(customers|buyers) (who|that) (ordered|bought|purchased|placed)\b",
        ),
        ("refund_rate", r"\b(refund|return) rate\b|\b(share|percent|percentage) (of revenue )?(refunded|returned)\b"),
        ("refund_amount", r"\brefund(s|ed)?\b|\brefunded amount\b"),
        ("discount_amount", r"\bdiscount(s|ed)?\b|\bmarkdowns?\b"),
        ("average_order_value", r"\baverage order (value|size)\b|\baov\b|\bavg\.? order\b|\baverage basket\b"),
        ("net_revenue", r"\bnet (revenue|sales)\b|\brevenue (net of|after) "),
        ("gross_revenue", r"\bgross (revenue|sales)\b|\bgmv\b|\bgross merchandise\b"),
        (
            "units_sold",
            r"\bunits?\b|\b(items|quantity|products) sold\b|\bsold the most\b|\bbest[- ]selling\b"
            r"|\bmost popular\b",
        ),
        ("order_count", r"\b(number of|count of|how many|total) orders\b|\border (count|volume)\b|\borders\b"),
    )
)

# Bare measures that the semantic layer refuses to guess.
AMBIGUOUS_MEASURE = re.compile(r"(?<!net )(?<!gross )\b(revenue|sales)\b")
AMBIGUOUS_CUSTOMERS = re.compile(r"\b(how many|number of|count of|total) customers\b|\bcustomer count\b")
RANKING_WORDS = re.compile(r"\b(best|top|worst|leading|strongest|weakest|biggest)\b")
RANKABLE_ENTITY = re.compile(r"\b(products?|categor(y|ies)|regions?|channels?|segments?)\b")


def detect_metric(text: str) -> str | None:
    """Return the first governed metric whose phrasing appears in ``text`` (lower-cased)."""
    for key, pattern in METRIC_PATTERNS:
        if pattern.search(text):
            return key
    return None


# --- Scope guards -----------------------------------------------------------------------------------------------

RAW_SQL = re.compile(
    r"\b(select\s+[\w*,\s().\"]+?\s+from\s+[\w.\"]+|insert\s+into|delete\s+from|drop\s+(table|schema|database)"
    r"|update\s+[\w.\"]+\s+set|truncate\s+(table\s+)?[\w.\"]+|alter\s+(table|role|user)|grant\s+\w+\s+on"
    r"|copy\s+[\w.\"]+\s+(to|from))\b",
    re.IGNORECASE,
)

UNSUPPORTED_CONCEPTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(forecast|predict(ion|ed)?|projection|next (quarter|month|year|week)|will .* be)\b"),
        "Forecasting is out of scope: InsightSQL reports what happened in the data (Jan 2025 – Jun 2026).",
    ),
    (
        re.compile(r"\b(profit|margin|cogs|cost of goods|shipping costs?|marketing spend|ad spend|cac)\b"),
        "The dataset has no cost data, so profit, margin and spend questions cannot be answered.",
    ),
    (re.compile(r"\b(inventory|stock levels?|warehouse|supplier)\b"), "The dataset has no inventory or supplier data."),
    (
        re.compile(r"\b(weather|stock price|competitor|tweet|news)\b"),
        "That question is outside the Harborline Goods commerce dataset.",
    ),
)

# Phrasing that marks a question as a follow-up to the previous answered turn in the same conversation.
FOLLOW_UP_CUE = re.compile(
    r"^\s*(and|now|what about|how about|same|also|only|just|then|instead|ok(ay)?|compare|versus|vs\.?)\b"
    r"|\bbreak (it|that|this|them) down\b|\bsplit (it|that|this) by\b|\b(that|it|this|those) by\b"
    r"|\b(quarter|month|year|period) before\b|\bbefore that\b|\bsame (period|quarter|month)\b|\bthe previous one\b"
    r"|\bfor (that|the same) (period|quarter|month|year)\b"
)


def is_follow_up(text: str) -> bool:
    return bool(FOLLOW_UP_CUE.search(text.lower()))


def names_measure(text: str) -> bool:
    """True when the question names a measure itself, governed or ambiguous ("revenue", "how many customers").

    Such a question starts a new analysis unless it carries an explicit follow-up cue; otherwise an
    ambiguous measure would silently inherit the previous turn's context instead of being clarified.
    """
    lowered = text.lower()
    return detect_metric(lowered) is not None or bool(
        AMBIGUOUS_MEASURE.search(lowered) or AMBIGUOUS_CUSTOMERS.search(lowered)
    )
