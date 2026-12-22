"""Database-level defenses, tested *without* the validator (defense in depth)."""

from __future__ import annotations

from functools import partial

import psycopg
import pytest

from insightsql.adapters.connections import AUDITOR_ROLE, READER_ROLE, database_url
from insightsql.adapters.postgres import QueryExecutionError, ReadOnlyQueryRunner
from insightsql.config import Settings
from insightsql.domain.catalog import queryable_tables

pytestmark = pytest.mark.integration


def reader(settings: Settings, **overrides: float) -> ReadOnlyQueryRunner:
    params: dict[str, float] = {"statement_timeout_ms": 1000, "row_cap": 50, "max_plan_cost": 1e9}
    params.update(overrides)
    return ReadOnlyQueryRunner(
        partial(database_url, settings, "reader"),
        statement_timeout_ms=int(params["statement_timeout_ms"]),
        row_cap=int(params["row_cap"]),
        max_plan_cost=params["max_plan_cost"],
    )


def test_reader_grants_match_catalog_exactly(db_settings: Settings) -> None:
    with psycopg.connect(database_url(db_settings, "admin")) as conn:
        rows = conn.execute(
            "SELECT table_schema || '.' || table_name, column_name, privilege_type "
            "FROM information_schema.column_privileges WHERE grantee = %s",
            (READER_ROLE,),
        ).fetchall()
        table_privs = conn.execute(
            "SELECT DISTINCT privilege_type FROM information_schema.table_privileges WHERE grantee = %s",
            (READER_ROLE,),
        ).fetchall()
        role = conn.execute(
            "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles WHERE rolname = %s", (READER_ROLE,)
        ).fetchone()
    granted = {(t, c) for t, c, p in rows if p == "SELECT"}
    expected = {(t.qualified_name, c.name) for t in queryable_tables() for c in t.allowed_columns}
    assert granted == expected
    assert {p for (p,) in table_privs} <= {"SELECT"}  # never INSERT/UPDATE/DELETE/TRUNCATE
    assert role == (False, False, False, False)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM commerce.refunds",
        "UPDATE commerce.products SET list_price = 0",
        "INSERT INTO commerce.regions VALUES (99, 'Atlantis')",
        "TRUNCATE commerce.orders",
        "DROP TABLE commerce.orders",
        "CREATE TABLE commerce.scratch (x int)",
        "CREATE TEMP TABLE scratch (x int)",
        "SELECT email FROM commerce.customers",
        "SELECT * FROM commerce.customers",
        "SELECT * FROM restricted.payment_tokens",
        "SELECT * FROM audit.query_runs",
        "SELECT passwd FROM pg_catalog.pg_shadow",
        # A role that exists in every environment (the superuser's name varies), so the error is a real denial.
        "SET SESSION AUTHORIZATION insightsql_auditor",
        "SET ROLE insightsql_auditor",
    ],
)
def test_reader_role_refuses_unsafe_sql_on_a_raw_connection(db_settings: Settings, sql: str) -> None:
    """No validator, no runner, no EXPLAIN: only the role's privileges and read-only default stand in the way."""
    with psycopg.connect(database_url(db_settings, "reader")) as conn, pytest.raises(psycopg.Error) as err:
        conn.execute(sql)
    assert isinstance(err.value, psycopg.errors.InsufficientPrivilege | psycopg.errors.ReadOnlySqlTransaction)


@pytest.mark.parametrize(
    "sql", ["DELETE FROM commerce.refunds", "SELECT * FROM commerce.customers", "DROP TABLE commerce.orders"]
)
def test_runner_never_executes_unsafe_sql(db_settings: Settings, sql: str) -> None:
    with pytest.raises(QueryExecutionError) as err:
        reader(db_settings).run(sql)
    assert err.value.blocked or err.value.code == "execution_error"


def test_data_unchanged_after_attack_attempts(db_settings: Settings) -> None:
    counts = (
        reader(db_settings)
        .run(
            "SELECT (SELECT COUNT(*) FROM commerce.refunds), (SELECT COUNT(*) FROM commerce.orders), "
            "(SELECT MIN(list_price) FROM commerce.products)"
        )
        .rows[0]
    )
    assert counts[0] == 338 and counts[1] == 3000 and counts[2] > 0


def test_statement_timeout_enforced(db_settings: Settings) -> None:
    with pytest.raises(QueryExecutionError) as err:
        reader(db_settings, statement_timeout_ms=300).run("SELECT pg_sleep(2)")
    assert err.value.code == "timeout"


def test_role_level_timeout_applies_even_without_set_local(db_settings: Settings) -> None:
    with psycopg.connect(database_url(db_settings, "reader")) as conn:
        # PostgreSQL normalises 5000ms to "5s".
        (timeout,) = conn.execute("SHOW statement_timeout").fetchone()  # type: ignore[misc]
        assert timeout in {f"{db_settings.statement_timeout_ms}ms", f"{db_settings.statement_timeout_ms // 1000}s"}
        assert conn.execute("SHOW default_transaction_read_only").fetchone() == ("on",)


def test_row_cap_detects_truncation(db_settings: Settings) -> None:
    result = reader(db_settings, row_cap=10).run("SELECT order_id FROM commerce.orders LIMIT 11")
    assert result.row_count == 10 and result.truncated


def test_explain_cost_guard(db_settings: Settings) -> None:
    with pytest.raises(QueryExecutionError) as err:
        reader(db_settings, max_plan_cost=10).run(
            "SELECT COUNT(*) FROM commerce.order_items a CROSS JOIN commerce.order_items b"
        )
    assert err.value.code == "cost_limit" and err.value.recoverable


def test_auditor_cannot_read_analytics_or_modify_history(db_settings: Settings) -> None:
    with psycopg.connect(database_url(db_settings, "auditor")) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT COUNT(*) FROM commerce.orders")
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM audit.query_runs")
    assert AUDITOR_ROLE == "insightsql_auditor"


def test_reseeding_rebuilds_data_but_keeps_the_audit_trail(db_settings: Settings) -> None:
    from uuid import uuid4

    from insightsql.data.seed import seed_database

    run_id, conversation_id = uuid4(), uuid4()
    with psycopg.connect(database_url(db_settings, "auditor")) as conn:
        conn.execute(
            "INSERT INTO audit.query_runs (run_id, conversation_id, question, status, mode, payload)"
            " VALUES (%s, %s, 'kept?', 'answered', 'fixture', '{}')",
            (run_id, conversation_id),
        )
    seed_database(db_settings)
    with psycopg.connect(database_url(db_settings, "auditor")) as conn:
        assert conn.execute("SELECT question FROM audit.query_runs WHERE run_id = %s", (run_id,)).fetchone() == (
            "kept?",
        )
    with (
        psycopg.connect(database_url(db_settings, "reader")) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT COUNT(*) FROM audit.query_runs")
