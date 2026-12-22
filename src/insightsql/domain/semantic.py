"""Governed semantic layer: metric definitions, dimensions and the intent → SQL compiler.

Metric definitions live here in application code, not in a prompt. When a planner selects a governed metric, the SQL
is compiled from these definitions, so a model cannot quietly redefine "net revenue". The compiled SQL still passes
the same AST policy and read-only execution path as any other SQL.

Business rules encoded below
----------------------------
* Revenue metrics count ``status = 'completed'`` orders only and attribute revenue (and its refunds) to the *order*
  date. Refunds are pre-aggregated per order line before joining because a line can be refunded more than once
  (joining raw refunds would fan out and double-count line revenue).
* Customers with no region are reported as 'Unassigned' (LEFT JOIN) rather than silently dropped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from insightsql.domain.models import QueryIntent, TimeWindow
from insightsql.domain.timewindows import full_coverage_window, previous_period

Unit = Literal["usd", "count", "percent"]
MetricFamily = Literal["line", "repeat", "churn", "signup"]


class UnsupportedIntentError(ValueError):
    """The intent asks for a combination the semantic layer cannot answer faithfully."""

    def __init__(self, message: str, *, supported_dimensions: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.supported_dimensions = supported_dimensions


@dataclass(frozen=True)
class Dimension:
    key: str
    label: str
    expression: str  # SQL over the order_lines / customer CTE columns
    needs: frozenset[str]  # joins required: product, customer, region
    temporal: bool = False


DIMENSIONS: dict[str, Dimension] = {
    d.key: d
    for d in (
        Dimension("category", "Category", "p.category", frozenset({"product"})),
        Dimension("product", "Product", "p.name", frozenset({"product"})),
        Dimension("region", "Region", "COALESCE(r.name, 'Unassigned')", frozenset({"customer", "region"})),
        Dimension("segment", "Customer segment", "c.segment", frozenset({"customer"})),
        Dimension("channel", "Channel", "o.channel", frozenset()),
        Dimension("month", "Month", "TO_CHAR(o.ordered_at, 'YYYY-MM')", frozenset(), temporal=True),
        Dimension("quarter", "Quarter", "TO_CHAR(o.ordered_at, 'YYYY-\"Q\"Q')", frozenset(), temporal=True),
    )
}

# Filter values the semantic layer recognises, used for validation and by the fixture planner.
DIMENSION_VALUES: dict[str, tuple[str, ...]] = {
    "category": ("Apparel", "Footwear", "Outdoor", "Home & Kitchen", "Electronics", "Beauty", "Books", "Pet Supplies"),
    "region": ("Northeast", "Southeast", "Midwest", "Southwest", "West", "Pacific Northwest", "Unassigned"),
    "segment": ("consumer", "small_business"),
    "channel": ("web", "mobile_app", "marketplace"),
}


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: Unit
    family: MetricFamily
    definition: str
    aggregate: str = ""  # SQL aggregate over order_lines (line family only)
    dimensions: tuple[str, ...] = tuple(DIMENSIONS)


METRICS: dict[str, Metric] = {
    m.key: m
    for m in (
        Metric(
            "gross_revenue",
            "Gross revenue",
            "usd",
            "line",
            "Sum of quantity × unit price on completed orders, before discounts and refunds.",
            "ROUND(SUM(gross_amount), 2)",
        ),
        Metric(
            "net_revenue",
            "Net revenue",
            "usd",
            "line",
            "Gross revenue minus line discounts minus refunds, on completed orders, attributed to the order date.",
            "ROUND(SUM(gross_amount - discount_amount - refunded_amount), 2)",
        ),
        Metric(
            "discount_amount",
            "Discounts",
            "usd",
            "line",
            "Sum of line discounts on completed orders (NULL discount counts as 0).",
            "ROUND(SUM(discount_amount), 2)",
        ),
        Metric(
            "refund_amount",
            "Refunded amount",
            "usd",
            "line",
            "Sum of refunds issued against lines of completed orders, attributed to the order date.",
            "ROUND(SUM(refunded_amount), 2)",
        ),
        Metric(
            "refund_rate",
            "Refund rate",
            "percent",
            "line",
            "Refunded amount ÷ (gross revenue − discounts) on completed orders, as a percentage.",
            "ROUND(100.0 * SUM(refunded_amount) / NULLIF(SUM(gross_amount - discount_amount), 0), 2)",
        ),
        Metric(
            "units_sold", "Units sold", "count", "line", "Sum of line quantities on completed orders.", "SUM(quantity)"
        ),
        Metric(
            "order_count",
            "Orders",
            "count",
            "line",
            "Number of distinct completed orders (an order spanning categories counts once per category).",
            "COUNT(DISTINCT order_id)",
        ),
        Metric(
            "average_order_value",
            "Average order value",
            "usd",
            "line",
            "(Gross revenue − discounts) ÷ distinct completed orders. Refunds are not deducted.",
            "ROUND(SUM(gross_amount - discount_amount) / NULLIF(COUNT(DISTINCT order_id), 0), 2)",
        ),
        Metric(
            "active_customers",
            "Active customers",
            "count",
            "line",
            "Distinct customers with at least one completed order in the period.",
            "COUNT(DISTINCT customer_id)",
        ),
        Metric(
            "repeat_customers",
            "Repeat customers",
            "count",
            "repeat",
            "Customers with two or more completed orders within the period.",
            dimensions=("region", "segment"),
        ),
        Metric(
            "churn_proxy_rate",
            "Churn proxy rate",
            "percent",
            "churn",
            "Share of customers active (completed order) in the previous equal period who placed no completed "
            "order in this period. A proxy: there is no subscription or cancellation event in the data.",
            dimensions=("region", "segment"),
        ),
        Metric(
            "new_customers",
            "New customers",
            "count",
            "signup",
            "Customers whose signup_date falls in the period.",
            dimensions=("region", "segment", "month", "quarter"),
        ),
    )
}


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    metric: Metric
    window: TimeWindow
    dimensions: tuple[Dimension, ...]


def _date_literal(d: date) -> str:
    return f"DATE '{d.isoformat()}'"


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _validate_filters(intent: QueryIntent, metric: Metric) -> list[tuple[Dimension, list[str]]]:
    resolved: list[tuple[Dimension, list[str]]] = []
    for f in intent.filters:
        dim = DIMENSIONS.get(f.dimension)
        if dim is None or dim.temporal:
            raise UnsupportedIntentError(f"Cannot filter on '{f.dimension}'.")
        if dim.key not in metric.dimensions:
            raise UnsupportedIntentError(
                f"{metric.label} cannot be filtered by {dim.label.lower()}.", supported_dimensions=metric.dimensions
            )
        known = DIMENSION_VALUES.get(dim.key)
        canon: list[str] = []
        for v in f.values:
            match = next((k for k in known if k.lower() == v.lower()), None) if known else v
            # Unknown values for enumerated dimensions are kept verbatim: the query then honestly returns no rows.
            canon.append(match if match is not None else v)
        resolved.append((dim, canon))
    return resolved


def compile_intent(intent: QueryIntent) -> CompiledQuery:
    """Compile a governed-metric intent to PostgreSQL. Raises ``UnsupportedIntentError`` when not expressible."""
    metric = METRICS.get(intent.metric)
    if metric is None:
        raise UnsupportedIntentError(f"'{intent.metric}' is not a governed metric.")
    dims: list[Dimension] = []
    for key in intent.dimensions:
        dim = DIMENSIONS.get(key)
        if dim is None:
            raise UnsupportedIntentError(f"Unknown dimension '{key}'.", supported_dimensions=metric.dimensions)
        if key not in metric.dimensions:
            raise UnsupportedIntentError(
                f"{metric.label} cannot be broken down by {dim.label.lower()}.", supported_dimensions=metric.dimensions
            )
        dims.append(dim)
    filters = _validate_filters(intent, metric)
    window = intent.time_window or full_coverage_window()

    if metric.family == "line":
        sql = _compile_line(metric, dims, filters, window, intent)
    elif metric.family == "repeat":
        sql = _compile_repeat(metric, dims, filters, window, intent)
    elif metric.family == "churn":
        sql = _compile_churn(metric, dims, filters, window, intent)
    else:
        sql = _compile_signup(metric, dims, filters, window, intent)
    return CompiledQuery(sql=sql, metric=metric, window=window, dimensions=tuple(dims))


def _order_and_limit(metric: Metric, dims: list[Dimension], intent: QueryIntent) -> str:
    temporal = [d.key for d in dims if d.temporal]
    if intent.sort or not temporal:
        direction = (intent.sort or "desc").upper()
        order = f"ORDER BY {metric.key} {direction} NULLS LAST" if dims else ""
        tiebreak = ", " + ", ".join(d.key for d in dims) if dims else ""
        order = order + tiebreak if order else ""
    else:
        order = "ORDER BY " + ", ".join(temporal + [d.key for d in dims if not d.temporal])
    limit = f"\nLIMIT {intent.limit}" if intent.limit and dims else ""
    return (f"\n{order}" if order else "") + limit


def _joins(needs: set[str]) -> str:
    """Only the joins the requested dimensions/filters need, so generated SQL stays readable."""
    parts = []
    if "product" in needs:
        parts.append("JOIN commerce.products p ON p.product_id = oi.product_id")
    if "customer" in needs:
        parts.append("JOIN commerce.customers c ON c.customer_id = o.customer_id")
    if "region" in needs:
        parts.append("LEFT JOIN commerce.regions r ON r.region_id = c.region_id")
    return "".join(f"\n  {p}" for p in parts)


def _filter_clause(filters: list[tuple[Dimension, list[str]]]) -> str:
    return "".join(f"\n    AND {dim.expression} IN ({', '.join(_quote(v) for v in values)})" for dim, values in filters)


def _compile_line(
    metric: Metric,
    dims: list[Dimension],
    filters: list[tuple[Dimension, list[str]]],
    window: TimeWindow,
    intent: QueryIntent,
) -> str:
    needs: set[str] = set()
    for d in dims + [f[0] for f in filters]:
        needs |= d.needs
    select_dims = "".join(f"\n    {d.expression} AS {d.key}," for d in dims)
    group_by = ("\nGROUP BY " + ", ".join(d.key for d in dims)) if dims else ""
    dim_cols = "".join(f"{d.key}, " for d in dims)
    return f"""WITH refunds_by_item AS (
  SELECT order_item_id, SUM(amount) AS refunded_amount
  FROM commerce.refunds
  GROUP BY order_item_id
),
order_lines AS (
  SELECT{select_dims}
    o.order_id,
    o.customer_id,
    oi.quantity,
    oi.quantity * oi.unit_price AS gross_amount,
    COALESCE(oi.discount_amount, 0) AS discount_amount,
    COALESCE(rf.refunded_amount, 0) AS refunded_amount
  FROM commerce.orders o
  JOIN commerce.order_items oi ON oi.order_id = o.order_id{_joins(needs)}
  LEFT JOIN refunds_by_item rf ON rf.order_item_id = oi.order_item_id
  WHERE o.status = 'completed'
    AND o.ordered_at >= {_date_literal(window.start)}
    AND o.ordered_at < {_date_literal(window.end)}{_filter_clause(filters)}
)
SELECT {dim_cols}{metric.aggregate} AS {metric.key}
FROM order_lines{group_by}{_order_and_limit(metric, dims, intent)}"""


def _customer_dims(dims: list[Dimension], filters: list[tuple[Dimension, list[str]]]) -> tuple[str, str, str, str]:
    needs: set[str] = set()
    for d in dims + [f[0] for f in filters]:
        needs |= d.needs
    joins = "\nJOIN commerce.customers c ON c.customer_id = x.customer_id"
    if "region" in needs:
        joins += "\nLEFT JOIN commerce.regions r ON r.region_id = c.region_id"
    select_dims = "".join(f"{d.expression} AS {d.key}, " for d in dims)
    group_by = ("\nGROUP BY " + ", ".join(d.key for d in dims)) if dims else ""
    where = ""
    if filters:
        where = "\nWHERE " + " AND ".join(
            f"{dim.expression} IN ({', '.join(_quote(v) for v in values)})" for dim, values in filters
        )
    return joins, select_dims, group_by, where


def _compile_repeat(
    metric: Metric,
    dims: list[Dimension],
    filters: list[tuple[Dimension, list[str]]],
    window: TimeWindow,
    intent: QueryIntent,
) -> str:
    joins, select_dims, group_by, where = _customer_dims(dims, filters)
    return f"""WITH customer_orders AS (
  SELECT o.customer_id, COUNT(*) AS completed_orders
  FROM commerce.orders o
  WHERE o.status = 'completed'
    AND o.ordered_at >= {_date_literal(window.start)}
    AND o.ordered_at < {_date_literal(window.end)}
  GROUP BY o.customer_id
)
SELECT {select_dims}SUM(CASE WHEN x.completed_orders >= 2 THEN 1 ELSE 0 END) AS {metric.key}
FROM customer_orders x{joins}{where}{group_by}{_order_and_limit(metric, dims, intent)}"""


def _compile_churn(
    metric: Metric,
    dims: list[Dimension],
    filters: list[tuple[Dimension, list[str]]],
    window: TimeWindow,
    intent: QueryIntent,
) -> str:
    prior = previous_period(window)
    joins, select_dims, group_by, where = _customer_dims(dims, filters)
    return f"""WITH prior_active AS (
  SELECT DISTINCT o.customer_id
  FROM commerce.orders o
  WHERE o.status = 'completed'
    AND o.ordered_at >= {_date_literal(prior.start)}
    AND o.ordered_at < {_date_literal(prior.end)}
),
current_active AS (
  SELECT DISTINCT o.customer_id
  FROM commerce.orders o
  WHERE o.status = 'completed'
    AND o.ordered_at >= {_date_literal(window.start)}
    AND o.ordered_at < {_date_literal(window.end)}
),
x AS (
  SELECT pa.customer_id, CASE WHEN ca.customer_id IS NULL THEN 1 ELSE 0 END AS churned
  FROM prior_active pa
  LEFT JOIN current_active ca ON ca.customer_id = pa.customer_id
)
SELECT {select_dims}ROUND(100.0 * SUM(x.churned) / NULLIF(COUNT(*), 0), 2) AS {metric.key}
FROM x{joins}{where}{group_by}{_order_and_limit(metric, dims, intent)}"""


def _compile_signup(
    metric: Metric,
    dims: list[Dimension],
    filters: list[tuple[Dimension, list[str]]],
    window: TimeWindow,
    intent: QueryIntent,
) -> str:
    # Signup metrics use customers.signup_date as the time axis.
    expr = {"month": "TO_CHAR(c.signup_date, 'YYYY-MM')", "quarter": "TO_CHAR(c.signup_date, 'YYYY-\"Q\"Q')"}
    needs = {"region"} if any("region" in d.needs for d in dims + [f[0] for f in filters]) else set()
    joins = "\nLEFT JOIN commerce.regions r ON r.region_id = c.region_id" if needs else ""
    select_dims = "".join(f"{expr.get(d.key, d.expression)} AS {d.key}, " for d in dims)
    group_by = ("\nGROUP BY " + ", ".join(d.key for d in dims)) if dims else ""
    where = "".join(f"\n  AND {dim.expression} IN ({', '.join(_quote(v) for v in values)})" for dim, values in filters)
    return f"""SELECT {select_dims}COUNT(*) AS {metric.key}
FROM commerce.customers c{joins}
WHERE c.signup_date >= {_date_literal(window.start)}
  AND c.signup_date < {_date_literal(window.end)}{where}{group_by}{_order_and_limit(metric, dims, intent)}"""
