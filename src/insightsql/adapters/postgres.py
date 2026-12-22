"""PostgreSQL adapters: the read-only query runner and the audit store.

The query runner is the last line of defense and assumes the validator might be wrong. Every query runs:

* as ``insightsql_reader`` (SELECT-only, column-level grants, ``default_transaction_read_only``),
* inside a transaction explicitly marked READ ONLY and always rolled back,
* with ``SET LOCAL statement_timeout`` / ``lock_timeout``,
* after an ``EXPLAIN`` cost check (EXPLAIN without ANALYZE does not execute the query),
* fetching at most ``row_cap + 1`` rows (the extra row only signals truncation).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

import psycopg
from psycopg import errors as pg_errors
from psycopg import sql
from psycopg.types.json import Jsonb

from insightsql.adapters.connections import DatabaseUnavailableError
from insightsql.domain.results import ExecutionResult, ResultColumn

UrlFactory = Callable[[], str]


class QueryExecutionError(Exception):
    """A validated query failed at execution time."""

    def __init__(self, code: str, message: str, *, recoverable: bool, blocked: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.recoverable = recoverable
        # True when the *database* refused for a privilege/read-only reason: the defense-in-depth layer fired.
        self.blocked = blocked


_NUMERIC_TYPES = {"int2", "int4", "int8", "numeric", "float4", "float8"}
_DATE_TYPES = {"date", "timestamp", "timestamptz"}


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def _column_type(conn: psycopg.Connection, oid: int) -> str:
    info = conn.adapters.types.get(oid)
    name = info.name if info else ""
    if name in _NUMERIC_TYPES:
        return "number"
    if name in _DATE_TYPES:
        return "date"
    if name == "bool":
        return "boolean"
    return "text"


class ReadOnlyQueryRunner:
    """Executes already-validated SQL under the least-privilege reader role."""

    def __init__(
        self, url_factory: UrlFactory, *, statement_timeout_ms: int, row_cap: int, max_plan_cost: float
    ) -> None:
        self._url_factory = url_factory
        self._timeout_ms = statement_timeout_ms
        self._row_cap = row_cap
        self._max_plan_cost = max_plan_cost

    def _connect(self) -> psycopg.Connection:
        try:
            conn = psycopg.connect(self._url_factory(), connect_timeout=5)
        except psycopg.OperationalError as exc:
            raise DatabaseUnavailableError(f"Cannot connect to the analytics database: {exc}") from exc
        conn.read_only = True  # BEGIN READ ONLY for every transaction on this connection
        return conn

    def run(self, query: str) -> ExecutionResult:
        """Run ``query`` (already validated and row-capped). Raises ``QueryExecutionError`` on failure."""
        started = time.perf_counter()
        with self._connect() as conn, conn.transaction(force_rollback=True):
            try:
                conn.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(f"{self._timeout_ms}ms")))
                conn.execute("SET LOCAL lock_timeout = '1s'")
                # Query text comes from the validator's rendered AST, never directly from a user or model string.
                plan = conn.execute(sql.SQL("EXPLAIN (FORMAT JSON) ") + sql.SQL(query)).fetchone()
                cost = float(plan[0][0]["Plan"]["Total Cost"]) if plan else 0.0
                if cost > self._max_plan_cost:
                    raise QueryExecutionError(
                        "cost_limit",
                        f"Estimated plan cost {cost:,.0f} exceeds the limit {self._max_plan_cost:,.0f}. "
                        "Narrow the time window or aggregate further.",
                        recoverable=True,
                    )
                cursor = conn.execute(sql.SQL(query))
                raw_rows = cursor.fetchmany(self._row_cap + 1)
                description = cursor.description or []
            except pg_errors.QueryCanceled as exc:
                raise QueryExecutionError(
                    "timeout", f"Query exceeded the {self._timeout_ms} ms statement timeout.", recoverable=False
                ) from exc
            except (pg_errors.InsufficientPrivilege, pg_errors.ReadOnlySqlTransaction) as exc:
                raise QueryExecutionError(
                    "db_denied",
                    f"The database refused the query: {exc.diag.message_primary}",
                    recoverable=False,
                    blocked=True,
                ) from exc
            except (psycopg.ProgrammingError, psycopg.DataError, psycopg.NotSupportedError) as exc:
                # Syntax/undefined-object/data errors. Privilege errors (also ProgrammingErrors) are handled above.
                raise QueryExecutionError(
                    "execution_error", f"PostgreSQL error: {exc.diag.message_primary}", recoverable=True
                ) from exc
            columns = [ResultColumn(d.name, _column_type(conn, d.type_code)) for d in description]

        truncated = len(raw_rows) > self._row_cap
        rows = [[_json_value(v) for v in row] for row in raw_rows[: self._row_cap]]
        return ExecutionResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
            plan_cost=cost,
        )

    def ping(self) -> None:
        """Readiness probe: can the reader role connect and see the analytics schema?"""
        with self._connect() as conn, conn.transaction(force_rollback=True):
            conn.execute("SELECT 1 FROM commerce.orders LIMIT 1")


class AuditStore(Protocol):
    def save(self, record: dict[str, Any]) -> None: ...
    def get(self, run_id: UUID) -> dict[str, Any] | None: ...
    def list_conversation(self, conversation_id: UUID, limit: int = 50) -> list[dict[str, Any]]: ...
    def recent(self, limit: int = 20) -> list[dict[str, Any]]: ...


class PostgresAuditStore:
    """Append-only audit trail in ``audit.query_runs`` written by the auditor role."""

    def __init__(self, url_factory: UrlFactory) -> None:
        self._url_factory = url_factory

    def _connect(self) -> psycopg.Connection:
        try:
            return psycopg.connect(self._url_factory(), connect_timeout=5)
        except psycopg.OperationalError as exc:
            raise DatabaseUnavailableError(f"Cannot connect to the audit store: {exc}") from exc

    def save(self, record: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit.query_runs (run_id, conversation_id, created_at, question, status, mode, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    record["run_id"],
                    record["conversation_id"],
                    record["created_at"],
                    record["question"],
                    record["status"],
                    record["mode"],
                    Jsonb(json.loads(json.dumps(record, default=str))),
                ),
            )

    def get(self, run_id: UUID) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM audit.query_runs WHERE run_id = %s", (run_id,)).fetchone()
        return dict(row[0]) if row else None

    def list_conversation(self, conversation_id: UUID, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM audit.query_runs WHERE conversation_id = %s ORDER BY created_at LIMIT %s",
                (conversation_id, limit),
            ).fetchall()
        return [dict(r[0]) for r in rows]

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM audit.query_runs ORDER BY created_at DESC LIMIT %s", (limit,)
            ).fetchall()
        return [dict(r[0]) for r in rows]

    def ping(self) -> None:
        with self._connect() as conn:
            conn.execute("SELECT 1 FROM audit.query_runs LIMIT 1")


class InMemoryAuditStore:
    """Test double with the same contract as ``PostgresAuditStore``."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def save(self, record: dict[str, Any]) -> None:
        self.records.append(json.loads(json.dumps(record, default=str)))

    def get(self, run_id: UUID) -> dict[str, Any] | None:
        return next((r for r in self.records if r["run_id"] == str(run_id)), None)

    def list_conversation(self, conversation_id: UUID, limit: int = 50) -> list[dict[str, Any]]:
        return [r for r in self.records if r["conversation_id"] == str(conversation_id)][:limit]

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(reversed(self.records))[:limit]

    def ping(self) -> None:
        return None
