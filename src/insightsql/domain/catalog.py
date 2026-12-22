"""Governance catalog: which tables and columns exist, which may be queried, and why.

This module is the single source of truth for the *application* allowlist. The database grants in
``insightsql/data/schema.sql`` are written to match it independently (an integration test asserts they agree), so a
validator bug does not silently widen database access and vice versa.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Sensitivity = Literal["public", "blocked"]


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    sql_type: str
    description: str
    sensitivity: Sensitivity = "public"


@dataclass(frozen=True)
class TableSpec:
    schema: str
    name: str
    description: str
    columns: tuple[ColumnSpec, ...]
    queryable: bool = True

    @property
    def qualified_name(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def allowed_columns(self) -> tuple[ColumnSpec, ...]:
        return tuple(c for c in self.columns if c.sensitivity == "public")


ANALYTICS_SCHEMA = "commerce"

CATALOG: tuple[TableSpec, ...] = (
    TableSpec(
        "commerce",
        "regions",
        "Sales regions customers are assigned to.",
        (
            ColumnSpec("region_id", "smallint", "Region identifier."),
            ColumnSpec("name", "text", "Region name, e.g. 'Northeast'."),
        ),
    ),
    TableSpec(
        "commerce",
        "customers",
        "Fictional customers. Direct identifiers are blocked by policy and not granted.",
        (
            ColumnSpec("customer_id", "text", "Opaque fictional customer ID (CUS-00001)."),
            ColumnSpec("full_name", "text", "Customer name (PII).", "blocked"),
            ColumnSpec("email", "text", "E-mail address (PII).", "blocked"),
            ColumnSpec("phone", "text", "Phone number (PII).", "blocked"),
            ColumnSpec("region_id", "smallint", "Region; NULL for ~3% of customers (shown as 'Unassigned')."),
            ColumnSpec("segment", "text", "'consumer' or 'small_business'."),
            ColumnSpec("signup_date", "date", "Account creation date."),
        ),
    ),
    TableSpec(
        "commerce",
        "products",
        "Product catalogue (80 products in 8 categories).",
        (
            ColumnSpec("product_id", "text", "Product identifier (PRD-001)."),
            ColumnSpec("name", "text", "Product name."),
            ColumnSpec("category", "text", "Product category, e.g. 'Outdoor'."),
            ColumnSpec("list_price", "numeric(10,2)", "Current list price in USD."),
            ColumnSpec("launched_on", "date", "Launch date."),
        ),
    ),
    TableSpec(
        "commerce",
        "orders",
        "Customer orders. Only status = 'completed' counts toward revenue metrics.",
        (
            ColumnSpec("order_id", "text", "Order identifier."),
            ColumnSpec("customer_id", "text", "Ordering customer."),
            ColumnSpec("ordered_at", "timestamp", "Order timestamp (UTC, no time zone)."),
            ColumnSpec("status", "text", "'completed', 'cancelled' or 'pending'."),
            ColumnSpec("channel", "text", "'web', 'mobile_app' or 'marketplace'."),
        ),
    ),
    TableSpec(
        "commerce",
        "order_items",
        "Order lines. Line gross = quantity * unit_price.",
        (
            ColumnSpec("order_item_id", "text", "Line identifier."),
            ColumnSpec("order_id", "text", "Parent order."),
            ColumnSpec("product_id", "text", "Product sold."),
            ColumnSpec("quantity", "integer", "Units on the line (>= 1)."),
            ColumnSpec("unit_price", "numeric(10,2)", "Price charged per unit in USD."),
            ColumnSpec("discount_amount", "numeric(10,2)", "Line discount in USD; NULL means no discount."),
        ),
    ),
    TableSpec(
        "commerce",
        "refunds",
        "Refunds against order lines. A line can have several partial refunds: aggregate before joining.",
        (
            ColumnSpec("refund_id", "text", "Refund identifier."),
            ColumnSpec("order_item_id", "text", "Refunded order line."),
            ColumnSpec("refunded_at", "timestamp", "Refund timestamp."),
            ColumnSpec("amount", "numeric(10,2)", "Refunded amount in USD."),
            ColumnSpec("reason", "text", "Refund reason code."),
        ),
    ),
    TableSpec(
        "restricted",
        "payment_tokens",
        "Payment instrument tokens. Not queryable by analysts.",
        (
            ColumnSpec("customer_id", "text", "Customer.", "blocked"),
            ColumnSpec("card_brand", "text", "Card brand.", "blocked"),
            ColumnSpec("card_last4", "text", "Last four digits.", "blocked"),
            ColumnSpec("token", "text", "Payment token.", "blocked"),
        ),
        queryable=False,
    ),
)


def queryable_tables() -> tuple[TableSpec, ...]:
    return tuple(t for t in CATALOG if t.queryable)


def table_by_name(name: str) -> TableSpec | None:
    """Look up a queryable table by bare or ``schema.table`` name (case-insensitive)."""
    lowered = name.lower()
    for table in queryable_tables():
        if lowered in (table.name, table.qualified_name):
            return table
    return None


def blocked_column_names() -> frozenset[str]:
    """Names of every blocked column on any table.

    The validator blocks these names wherever they appear as column references. That is deliberately conservative
    (an alias called ``email`` is also refused) because resolving every alias chain precisely is where validators
    tend to have holes; false refusals are acceptable, leaks are not.
    """
    return frozenset(c.name for t in CATALOG for c in t.columns if c.sensitivity == "blocked" and t.queryable)


def blocked_table_names() -> frozenset[str]:
    return frozenset(name for t in CATALOG if not t.queryable for name in (t.name, t.qualified_name))


def sqlglot_schema() -> dict[str, object]:
    """Schema for ``sqlglot.optimizer.qualify`` containing *only allowed columns*.

    Because blocked columns are absent, ``SELECT *`` expands to permitted columns only and any reference to an
    unlisted column fails to resolve.
    """
    schema: dict[str, dict[str, str]] = {}
    for table in queryable_tables():
        schema[table.name] = {c.name: c.sql_type for c in table.allowed_columns}
    return {ANALYTICS_SCHEMA: schema}
