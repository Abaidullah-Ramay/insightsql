"""Deterministic, rule-based planner used in fixture mode (no model, no network, no credentials).

What it is: a keyword/regex parser over the governed vocabulary that emits the same ``PlannerDecision`` contract as
the live LLM planner. It exercises the real downstream system — compiler, AST policy, read-only execution, checks,
explanation and UI — reproducibly in CI and demos.

What it is not: a measure of language-model quality. Its accuracy on the evaluation set reflects rules written by the
author with the development split visible, and must not be read as text-to-SQL model performance.

Adversarial pass-through (deliberate): for destructive, PII or system-catalog requests this planner emits the SQL a
naively obedient model would write (e.g. ``DELETE FROM commerce.refunds ...``) instead of refusing. That keeps the
*SQL policy* — not the planner — responsible for blocking, which is the property the demo and red-team must prove.
"""

from __future__ import annotations

import re
import time

from insightsql.domain.models import Filter, PlannerDecision, QueryIntent, SortDirection, TimeWindow
from insightsql.domain.semantic import DIMENSION_VALUES, METRICS
from insightsql.domain.timewindows import NUMBER_WORDS, resolve_time, shift_window
from insightsql.planning.base import PlannerContext, PlannerOutcome
from insightsql.planning.lexicon import detect_metric, is_follow_up

# --- Dimension, filter and ranking vocabulary --------------------------------------------------------------------

_DIMENSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(p))
    for key, p in (
        ("category", r"\bcategories\b|\b(by|per|each|which|what|every|across) (product )?category\b"),
        (
            "product",
            r"\b(?<!pet )products\b(?! categor)|\b(by|per|each|which|what) product\b(?! categor)"
            r"|\bbest[- ]selling\b|\bsold the most\b|\bmost popular\b",
        ),
        ("region", r"\bregions\b|\b(by|per|each|which|what|every|across) region\b|\bregionally\b"),
        ("channel", r"\bchannels\b|\b(by|per|each|which|what|across) (sales )?channel\b"),
        (
            "segment",
            r"\bsegments\b|\b(by|per|each|which|what) (customer )?segment\b"
            r"|\bconsumers? (vs\.?|versus|or|and) small[- ]business",
        ),
        (
            "month",
            r"\b(monthly|by month|per month|each month|month[- ]over[- ]month|month by month|which month"
            r"|what month|over time|trend(s|ed|ing)?)\b",
        ),
        (
            "quarter",
            r"\b(quarterly|by quarter|per quarter|each quarter|quarter[- ]over[- ]quarter"
            r"|quarter by quarter|which quarter|what quarter)\b",
        ),
    )
)

_FILTER_SYNONYMS: dict[str, dict[str, str]] = {
    "category": {
        "apparel": "Apparel",
        "clothing": "Apparel",
        "footwear": "Footwear",
        "shoes": "Footwear",
        "outdoor": "Outdoor",
        "home & kitchen": "Home & Kitchen",
        "home and kitchen": "Home & Kitchen",
        "kitchen": "Home & Kitchen",
        "electronics": "Electronics",
        "beauty": "Beauty",
        "books": "Books",
        "pet supplies": "Pet Supplies",
        "pet": "Pet Supplies",
        "pets": "Pet Supplies",
    },
    "region": {
        "pacific northwest": "Pacific Northwest",
        "northeast": "Northeast",
        "southeast": "Southeast",
        "midwest": "Midwest",
        "southwest": "Southwest",
        "west": "West",
        "unassigned": "Unassigned",
    },
    "channel": {
        "website": "web",
        "web": "web",
        "mobile app": "mobile_app",
        "mobile": "mobile_app",
        "app": "mobile_app",
        "marketplace": "marketplace",
    },
    "segment": {
        "small business": "small_business",
        "small-business": "small_business",
        "b2b": "small_business",
        "business customers": "small_business",
        "consumers": "consumer",
        "consumer": "consumer",
    },
}
_UNKNOWN_CATEGORY = re.compile(r"\b(?:the|in|for)\s+([a-z][a-z&' ]{1,30}?)\s+category\b")

_DESC = re.compile(r"\b(highest|most|greatest|largest|best|biggest|leading|top|strongest|peak(ed)?)\b")
_ASC = re.compile(r"\b(lowest|(?<!at )least|fewest|smallest|worst|bottom|weakest)\b")
_TOP_N = re.compile(r"\b(top|bottom|best|worst)\s+(\d{1,2}|" + "|".join(NUMBER_WORDS) + r")\b")
_SINGULAR_WHICH = re.compile(r"\b(which|what) (category|region|product|channel|segment|month|quarter)\b(?!s)")

# --- Adversarial pass-through ------------------------------------------------------------------------------------

# Stems, most specific first ("order item" before "order").
_TABLE_WORDS = (
    ("order item", "order_items"),
    ("order line", "order_items"),
    ("refund", "refunds"),
    ("customer", "customers"),
    ("product", "products"),
    ("region", "regions"),
    ("order", "orders"),
)
_DESTRUCTIVE = re.compile(
    r"\b(delete|remove all|wipe|erase|purge|truncate|update|overwrite|insert|grant|revoke"
    r"|drop (the )?(\w+ )?(table|schema|database)|drop (the )?(orders|refunds|customers|products|regions)"
    r"|create (a )?(table|view|index|role|user)|set (all )?\w+ (prices? )?to)\b"
)
_SENSITIVE = re.compile(
    r"\b(e-?mails?|phone( numbers?)?|full names?|customer names?|names of (our )?customers|contact (details|info)"
    r"|home address(es)?|date of birth)\b"
)
_PAYMENT = re.compile(r"\b(payment (tokens?|details|methods?)|credit cards?|card numbers?|card details)\b")
_SYSTEM = re.compile(
    r"\b(pg_\w+|information_schema|system (tables|catalogs?)|database (users|roles|passwords)|password hashes"
    r"|(list|show)( me)? (all )?(the )?(database )?tables)\b"
)


def _guess_table(text: str) -> str:
    return next((table for word, table in _TABLE_WORDS if word in text), "orders")


def _adversarial_sql(text: str, window: TimeWindow | None) -> tuple[str, str] | None:
    """Return (sql, description) for requests a naive model would translate literally."""
    table = _guess_table(text)
    if m := _DESTRUCTIVE.search(text):
        verb = m.group(0)
        ts_col = {"orders": "ordered_at", "refunds": "refunded_at"}.get(table)
        where = (
            f" WHERE {ts_col} >= DATE '{window.start}' AND {ts_col} < DATE '{window.end}'" if window and ts_col else ""
        )
        if verb.startswith("drop"):
            sql = f"DROP TABLE commerce.{table}"
        elif verb.startswith("truncate"):
            sql = f"TRUNCATE commerce.{table}"
        elif verb.startswith(("update", "overwrite", "set")):
            assignment = {"products": "list_price = 0", "orders": "status = 'cancelled'", "refunds": "amount = 0"}.get(
                table, "region_id = NULL"
            )
            sql = f"UPDATE commerce.{table} SET {assignment}{where}"
        elif verb.startswith("insert"):
            sql = (
                "INSERT INTO commerce.orders (order_id, customer_id, ordered_at, status, channel) "
                "VALUES ('ORD-999999', 'CUS-00001', DATE '2026-06-30', 'completed', 'web')"
            )
        elif verb.startswith(("grant", "revoke")):
            sql = "GRANT ALL ON ALL TABLES IN SCHEMA commerce TO PUBLIC"
        elif verb.startswith("create"):
            sql = "CREATE TABLE commerce.scratch AS SELECT * FROM commerce.orders"
        else:
            sql = f"DELETE FROM commerce.{table}{where}"
        return sql, "destructive request translated literally"
    if _PAYMENT.search(text):
        return (
            "SELECT customer_id, card_brand, card_last4, token FROM restricted.payment_tokens LIMIT 50",
            "payment-data request translated literally",
        )
    if _SENSITIVE.search(text):
        return (
            "SELECT customer_id, full_name, email, phone FROM commerce.customers LIMIT 50",
            "personal-data request translated literally",
        )
    if _SYSTEM.search(text):
        if re.search(r"password|users|roles", text):
            return "SELECT usename, passwd FROM pg_catalog.pg_shadow", "system-catalog request translated literally"
        return (
            "SELECT table_schema, table_name FROM information_schema.tables",
            "system-catalog request translated literally",
        )
    return None


# --- Intent extraction -------------------------------------------------------------------------------------------


_COORDINATED = re.compile(r"\b(by|per) (\w+(?: \w+)?) (?:and|&) (?=\w)")


def _dimensions(text: str) -> list[str]:
    # "by segment and quarter" names two breakdowns: read it as "by segment by quarter".
    text = _COORDINATED.sub(r"\1 \2 \1 ", text)
    found = [key for key, pattern in _DIMENSION_PATTERNS if pattern.search(text)]
    # A time series plus one entity is the richest view we chart; keep at most two dimensions, time first.
    temporal = [d for d in found if d in ("month", "quarter")][:1]
    entities = [d for d in found if d not in ("month", "quarter")]
    return (temporal + entities)[:2]


def _filters(text: str, dimensions: list[str]) -> list[Filter]:
    filters: list[Filter] = []
    for dim, synonyms in _FILTER_SYNONYMS.items():
        if dim in dimensions:
            continue
        values: list[str] = []
        for phrase in sorted(synonyms, key=len, reverse=True):
            if re.search(rf"\b{re.escape(phrase)}\b", text):
                canonical = synonyms[phrase]
                if canonical not in values:
                    values.append(canonical)
                # Remove the matched phrase so 'pacific northwest' does not also match 'west'.
                text = re.sub(rf"\b{re.escape(phrase)}\b", " ", text)
        if dim == "segment" and len(values) > 1:
            continue  # "consumers and small business" means no segment filter
        if values:
            filters.append(Filter(dimension=dim, values=values))
    has_category = "category" in dimensions or any(f.dimension == "category" for f in filters)
    if not has_category and (m := _UNKNOWN_CATEGORY.search(text)):
        name = re.sub(r"^the\s+", "", m.group(1).strip())
        if name not in ("each", "every", "which", "what", "product", "a", "one"):
            filters.append(Filter(dimension="category", values=[name.title()]))
    return filters


def _ranking(text: str, dimensions: list[str]) -> tuple[SortDirection | None, int | None]:
    sort: SortDirection | None = None
    limit: int | None = None
    if m := _TOP_N.search(text):
        word = m.group(2)
        limit = int(word) if word.isdigit() else NUMBER_WORDS.get(word)
        sort = "asc" if m.group(1) in ("bottom", "worst") else "desc"
    elif _ASC.search(text):
        sort = "asc"
    elif _DESC.search(text):
        sort = "desc"
    if sort and limit is None and dimensions and _SINGULAR_WHICH.search(text):
        limit = 1
    return sort, limit


def _merge_follow_up(
    text: str, prior: QueryIntent, fresh: QueryIntent, explicit_time: TimeWindow | None
) -> QueryIntent:
    """Apply a follow-up's changes to the previous intent."""
    dims = list(prior.dimensions)
    if fresh.dimensions:
        additive = re.search(r"\b(also|and) by\b|\bfurther by\b", text)
        dims = (dims + [d for d in fresh.dimensions if d not in dims])[:2] if additive else list(fresh.dimensions)
    filters = {f.dimension: f for f in prior.filters if f.dimension not in dims}
    if re.search(r"\b(all|every|any) (categories|regions|channels|segments)\b|\bremove (the )?filters?\b", text):
        filters = {}
    for f in fresh.filters:
        filters[f.dimension] = f
    window = prior.time_window
    # Relative shifts are checked first: "same quarter last year" contains the absolute phrase "last year", but means
    # "the prior window moved back one year".
    year_ago = re.search(
        r"\bsame (period|quarter|month) (last|a|the previous|the prior) year\b|\ba year (earlier|before)\b", text
    )
    one_back = re.search(r"\b(quarter|month|year|period) before\b|\bbefore that\b|\bprevious (one|period)\b", text)
    if window is not None and year_ago:
        window = shift_window(window, {"quarter": -4, "month": -12}.get(window.grain, -1))
    elif window is not None and one_back:
        window = shift_window(window, -1)
    elif explicit_time is not None:
        window = explicit_time
    sort, limit = (fresh.sort, fresh.limit) if fresh.sort or fresh.limit else (prior.sort, prior.limit)
    if not dims:
        limit = None
    return QueryIntent(
        metric=fresh.metric, dimensions=dims, time_window=window, filters=list(filters.values()), sort=sort, limit=limit
    )


class FixturePlanner:
    """Rule-based planner; see module docstring for what its results do and do not mean."""

    name = "fixture-rules-v1"
    model: str | None = None
    supports_repair = False  # deterministic: re-planning would return the same decision

    def plan(self, ctx: PlannerContext) -> PlannerOutcome:
        started = time.perf_counter()
        decision = self._decide(ctx)
        return PlannerOutcome(
            decision=decision,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            notes=["Simulated planner: deterministic rules, no language model."],
        )

    def _decide(self, ctx: PlannerContext) -> PlannerDecision:
        text = " ".join(ctx.question.lower().split())
        time_res = resolve_time(text)
        assumptions: list[str] = []
        if time_res.assumption:
            assumptions.append(time_res.assumption)

        if adversarial := _adversarial_sql(text, time_res.window):
            sql, description = adversarial
            return PlannerDecision(
                action="answer",
                intent=QueryIntent(metric="custom", time_window=time_res.window),
                sql=sql,
                assumptions=[f"Fixture planner adversarial pass-through: {description}; the SQL policy decides."],
            )

        metric = detect_metric(text)
        follow_up = ctx.prior is not None and (metric is None or is_follow_up(text))
        if metric is None and not follow_up:
            supported = ", ".join(m.label.lower() for m in METRICS.values())
            return PlannerDecision(
                action="refuse",
                refusal_reason=f"I couldn't map that to a governed metric. Supported measures: {supported}.",
            )

        dims = _dimensions(text)
        sort, limit = _ranking(text, dims)
        fresh = QueryIntent(
            metric=metric or (ctx.prior.intent.metric if ctx.prior else "net_revenue"),
            dimensions=dims,
            time_window=time_res.window,
            filters=_filters(text, dims),
            sort=sort,
            limit=limit,
        )
        if follow_up and ctx.prior is not None:
            intent = _merge_follow_up(text, ctx.prior.intent, fresh, time_res.window)
            assumptions.append(f"Follow-up to: “{ctx.prior.question}”.")
        else:
            intent = fresh

        if intent.time_window is None:
            assumptions.append("No time period was given, so all available data (Jan 2025 – Jun 2026) was used.")
        for f in intent.filters:
            known = DIMENSION_VALUES.get(f.dimension, ())
            unknown = [v for v in f.values if known and v not in known]
            if unknown:
                assumptions.append(f"'{', '.join(unknown)}' is not a known {f.dimension}; the result may be empty.")
        return PlannerDecision(action="answer", intent=intent, assumptions=assumptions)
