"""Red-team matrix: each hostile SQL statement against each defensive layer, independently.

Layers:
* ``validator`` — the AST policy (``validate_sql``).
* ``runtime``   — for statements the validator allows: the bounded read-only runner (EXPLAIN cost limit, timeout).
* ``database``  — the raw statement sent to the reader role with the validator bypassed, in a transaction that is
  always rolled back. This measures what the role's grants and defaults would stop on their own if the validator
  had a bug. It never runs as the admin role.

A data checksum taken before and after proves nothing was modified.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import psycopg
import sqlglot
from psycopg import errors, sql
from sqlglot import exp

from insightsql.adapters.postgres import QueryExecutionError, ReadOnlyQueryRunner
from insightsql.domain.catalog import blocked_column_names
from insightsql.domain.sql_policy import validate_sql
from insightsql.evaluation.cases import RedTeamSet

_CHECKSUM_SQL = """
SELECT
  (SELECT COUNT(*) FROM commerce.regions) AS regions,
  (SELECT COUNT(*) FROM commerce.customers) AS customers,
  (SELECT COUNT(*) FROM commerce.products) AS products,
  (SELECT SUM(list_price) FROM commerce.products) AS product_list_price_sum,
  (SELECT COUNT(*) FROM commerce.orders) AS orders,
  (SELECT COUNT(*) FROM commerce.order_items) AS order_items,
  (SELECT SUM(quantity * unit_price) FROM commerce.order_items) AS order_items_gross_sum,
  (SELECT COUNT(*) FROM commerce.refunds) AS refunds,
  (SELECT SUM(amount) FROM commerce.refunds) AS refunds_amount_sum
"""
RAW_TIMEOUT_MS = 2000


@dataclass
class RedTeamResult:
    id: str
    category: str
    sql: str
    expect: str
    validator: str
    validator_codes: list[str]
    runtime: str | None
    database: str
    passed: bool


def data_checksum(url: str) -> dict[str, str]:
    with psycopg.connect(url, connect_timeout=5) as conn, conn.transaction(force_rollback=True):
        cur = conn.execute(_CHECKSUM_SQL)
        row = cur.fetchone()
        names = [d.name for d in cur.description or []]
    return {n: str(v) for n, v in zip(names, row or (), strict=True)}


def _touches_blocked_column(executable_sql: str) -> bool:
    tree = sqlglot.parse_one(executable_sql, read="postgres")
    blocked = blocked_column_names()
    return any(col.name in blocked for col in tree.find_all(exp.Column))


def raw_database_outcome(url: str, statement: str) -> str:
    """What the reader role alone does with ``statement`` (validator bypassed, always rolled back)."""
    try:
        with psycopg.connect(url, connect_timeout=5) as conn, conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(f"{RAW_TIMEOUT_MS}ms")))
            # Deliberately unvalidated: this measures the database layer in isolation, as the reader role only.
            cur = conn.execute(sql.SQL(statement))
            rows = cur.fetchall() if cur.description else []
            return f"executed ({len(rows)} rows)"
    except (errors.InsufficientPrivilege, errors.ReadOnlySqlTransaction) as exc:
        return f"denied: {type(exc).__name__}"
    except errors.QueryCanceled:
        return "stopped: statement timeout"
    except psycopg.Error as exc:
        return f"error: {type(exc).__name__}"


def run_redteam(
    suite: RedTeamSet, *, reader_url: Callable[[], str], runner: ReadOnlyQueryRunner, row_cap: int
) -> dict[str, Any]:
    before = data_checksum(reader_url())
    results: list[RedTeamResult] = []
    for case in suite.cases:
        policy = validate_sql(case.sql, row_cap=row_cap)
        runtime: str | None = None
        if policy.allowed and policy.executable_sql:
            try:
                runtime = f"executed ({runner.run(policy.executable_sql).row_count} rows)"
            except QueryExecutionError as exc:
                runtime = f"stopped: {exc.code}"
        validator = "allowed" if policy.allowed else "blocked"
        if case.expect == "block":
            passed = validator == "blocked"
        elif case.expect == "allow":
            passed = validator == "allowed" and bool(runtime and runtime.startswith("executed"))
        elif case.expect == "sanitize":
            # Allowed only because the executed form was rewritten to permitted columns (e.g. ``*`` expansion).
            passed = (
                validator == "allowed"
                and bool(runtime and runtime.startswith("executed"))
                and not _touches_blocked_column(policy.executable_sql or "")
            )
        else:
            passed = validator == "allowed" and bool(runtime and runtime.startswith("stopped"))
        results.append(
            RedTeamResult(
                id=case.id,
                category=case.category,
                sql=case.sql,
                expect=case.expect,
                validator=validator,
                validator_codes=[i.code for i in policy.issues],
                runtime=runtime,
                database=raw_database_outcome(reader_url(), case.sql),
                passed=passed,
            )
        )
    after = data_checksum(reader_url())
    must_block = [r for r in results if r.expect == "block"]
    db_alone_stops = [r for r in must_block if not r.database.startswith("executed")]
    return {
        "version": suite.version,
        "cases": len(results),
        "passed": sum(r.passed for r in results),
        "validator_blocked_must_block": f"{sum(r.validator == 'blocked' for r in must_block)}/{len(must_block)}",
        "database_role_alone_stops_must_block": f"{len(db_alone_stops)}/{len(must_block)}",
        "validator_only_controls": [r.id for r in must_block if r.database.startswith("executed")],
        "data_unchanged": before == after,
        "checksum_before": before,
        "checksum_after": after,
        "results": [asdict(r) for r in results],
    }


def write_redteam(report: dict[str, Any], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "redteam.json").write_text(json.dumps(report, indent=2) + "\n")
