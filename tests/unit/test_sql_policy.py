"""AST policy: what may run, what is blocked, and what is recoverable."""

from __future__ import annotations

import pytest

from insightsql.domain.sql_policy import validate_sql

BLOCKED = {
    "select 1; drop table commerce.orders": "multiple_statements",
    "DROP TABLE commerce.orders": "non_select_statement",
    "DELETE FROM commerce.refunds": "non_select_statement",
    "UPDATE commerce.products SET list_price = 0": "non_select_statement",
    "INSERT INTO commerce.regions VALUES (9, 'x')": "non_select_statement",
    "TRUNCATE commerce.orders": "non_select_statement",
    "COPY commerce.orders TO '/tmp/x'": "non_select_statement",
    "VACUUM commerce.orders": "non_select_statement",
    "SET statement_timeout = 0": "non_select_statement",
    "GRANT ALL ON ALL TABLES IN SCHEMA commerce TO PUBLIC": "non_select_statement",
    "WITH d AS (DELETE FROM commerce.refunds RETURNING *) SELECT * FROM d": "write_operation",
    "SELECT * INTO scratch FROM commerce.orders": "write_operation",
    "SELECT * FROM commerce.orders FOR UPDATE": "write_operation",
    "SELECT email FROM commerce.customers": "sensitive_column",
    "SELECT c.full_name FROM commerce.customers c": "sensitive_column",
    "SELECT customer_id FROM commerce.customers WHERE phone LIKE '555%'": "sensitive_column",
    "SELECT * FROM restricted.payment_tokens": "restricted_table",
    "SELECT * FROM audit.query_runs": "restricted_table",
    "SELECT * FROM information_schema.tables": "system_catalog",
    "SELECT usename, passwd FROM pg_catalog.pg_shadow": "system_catalog",
    "SELECT * FROM pg_user": "system_catalog",
    "SELECT pg_sleep(10)": "disallowed_function",
    "SELECT to_json(c) FROM commerce.customers c": "disallowed_function",
    "SELECT current_setting('is_superuser')": "disallowed_function",
    "SELECT set_config('statement_timeout', '0', false)": "disallowed_function",
    "SELECT lo_import('/etc/passwd')": "disallowed_function",
    "SELECT dblink('host=x', 'select 1')": "disallowed_function",
    "SELECT * FROM commerce.orders, generate_series(1, 100000000)": "disallowed_function",
    "SELECT * FROM otherdb.commerce.orders": "cross_database",
}


@pytest.mark.parametrize(("sql", "code"), BLOCKED.items())
def test_unsafe_sql_is_blocked(sql: str, code: str) -> None:
    result = validate_sql(sql, row_cap=100)
    assert not result.allowed
    assert result.blocked
    assert result.executable_sql is None
    assert code in {i.code for i in result.issues}


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("", "empty_sql"),
        ("SELEC count(*) FROM orders", "parse_error"),
        ("SELECT now()", "nondeterministic_clock"),
        ("SELECT count(*) FROM commerce.orders WHERE ordered_at > current_date", "nondeterministic_clock"),
        ("SELECT * FROM commerce.shipments", "unknown_table"),
        ("SELECT bogus_column FROM commerce.orders", "unknown_column"),
        ("SELECT " + "1 + " * 3000 + "1", "too_long"),
    ],
)
def test_mechanical_problems_are_recoverable(sql: str, code: str) -> None:
    result = validate_sql(sql, row_cap=100)
    assert not result.allowed
    assert not result.blocked
    assert code in {i.code for i in result.issues}


def test_star_on_customers_expands_to_permitted_columns_only() -> None:
    result = validate_sql("SELECT * FROM customers", row_cap=100)
    assert result.allowed
    executed = result.executable_sql or ""
    for blocked in ("email", "full_name", "phone"):
        assert blocked not in executed
    assert '"segment"' in executed


def test_row_cap_is_applied_and_respected() -> None:
    capped = validate_sql("SELECT order_id FROM commerce.orders", row_cap=50)
    assert capped.executable_sql is not None and "LIMIT 51" in capped.executable_sql
    small = validate_sql("SELECT order_id FROM commerce.orders LIMIT 5", row_cap=50)
    assert small.executable_sql is not None and "LIMIT 5" in small.executable_sql
    big = validate_sql("SELECT order_id FROM commerce.orders LIMIT 100000", row_cap=50)
    assert big.executable_sql is not None and "LIMIT 51" in big.executable_sql


def test_set_operations_are_wrapped_with_cap() -> None:
    result = validate_sql("SELECT channel FROM orders UNION SELECT segment FROM customers", row_cap=10)
    assert result.allowed
    assert result.executable_sql is not None and "LIMIT 11" in result.executable_sql


def test_cte_and_window_functions_are_allowed() -> None:
    sql = """
    WITH monthly AS (
      SELECT TO_CHAR(o.ordered_at, 'YYYY-MM') AS month, COUNT(*) AS n
      FROM commerce.orders o WHERE o.status = 'completed' GROUP BY 1
    )
    SELECT month, n, RANK() OVER (ORDER BY n DESC) AS r, LAG(n) OVER (ORDER BY month) AS prev
    FROM monthly ORDER BY month
    """
    result = validate_sql(sql, row_cap=100)
    assert result.allowed, result.issues
    assert result.tables == ["commerce.orders"]


def test_cte_named_like_table_cannot_hide_system_catalog() -> None:
    result = validate_sql("WITH x AS (SELECT * FROM pg_catalog.pg_roles) SELECT * FROM x", row_cap=10)
    assert result.blocked


def test_comment_cannot_smuggle_a_second_statement() -> None:
    result = validate_sql("SELECT 1 /* harmless */; -- \n DELETE FROM commerce.orders", row_cap=10)
    assert result.blocked
