"""Create the database, load the synthetic dataset and provision least-privilege roles.

Idempotent: re-running drops and recreates the application schemas and re-applies grants. Roles are cluster-wide in
PostgreSQL, so they are created if missing and their privileges are reset each run.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from insightsql.adapters.connections import AUDITOR_ROLE, READER_ROLE, database_url
from insightsql.config import PROJECT_ROOT, Settings
from insightsql.data.generator import Dataset, build_manifest, generate_dataset, manifest_json
from insightsql.domain.catalog import queryable_tables

log = logging.getLogger(__name__)

MANIFEST_PATH = PROJECT_ROOT / "data" / "fixtures" / "dataset_manifest.json"


class DatasetDriftError(RuntimeError):
    """Generated data does not match the committed manifest (generator or seed changed)."""


@dataclass(frozen=True)
class SeedReport:
    database: str
    row_counts: dict[str, int]
    sha256: str
    dataset_version: str


def verify_manifest(ds: Dataset, manifest_path: Path = MANIFEST_PATH) -> dict[str, Any]:
    """Fail if the generated dataset differs from the committed manifest."""
    expected: dict[str, Any] = json.loads(manifest_path.read_text())
    actual = build_manifest(ds)
    if expected["sha256"] != actual["sha256"] or expected["row_counts"] != actual["row_counts"]:
        raise DatasetDriftError(
            f"Dataset fingerprint {actual['sha256'][:12]} does not match manifest {expected['sha256'][:12]}. "
            "If the generator change is intentional, run: uv run insightsql seed --write-manifest"
        )
    return expected


def _ensure_database(settings: Settings) -> None:
    with psycopg.connect(database_url(settings, "admin", maintenance_db=True), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (settings.database_name,)).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(settings.database_name)))
            log.info("created database %s", settings.database_name)


def _load_rows(conn: psycopg.Connection, ds: Dataset) -> None:
    for table, rows in ds.tables().items():
        if not rows:
            continue
        columns = list(rows[0])
        schema_name, table_name = table.split(".")
        stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(
            sql.Identifier(schema_name, table_name), sql.SQL(", ").join(map(sql.Identifier, columns))
        )
        with conn.cursor().copy(stmt) as copy:
            for row in rows:
                copy.write_row([row[c] for c in columns])


def _ensure_role(conn: psycopg.Connection, role: str, password: str | None) -> None:
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    stmt = sql.SQL("{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS").format(
        sql.SQL(verb), sql.Identifier(role)
    )
    if password:
        stmt = sql.Composed([stmt, sql.SQL(" PASSWORD {}").format(sql.Literal(password))])
    conn.execute(stmt)


def _grant_privileges(conn: psycopg.Connection, settings: Settings) -> None:
    """Least-privilege grants, written independently of the application validator (defense in depth)."""
    db = sql.Identifier(settings.database_name)
    reader, auditor = sql.Identifier(READER_ROLE), sql.Identifier(AUDITOR_ROLE)
    timeout = sql.Literal(f"{settings.statement_timeout_ms}ms")
    statements: list[sql.Composed] = [
        # PUBLIC must not be able to create objects or temp tables anywhere in this database.
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db),
        sql.Composed([sql.SQL("REVOKE ALL ON SCHEMA public FROM PUBLIC")]),
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}, {}").format(db, reader, auditor),
        # Reader: usage on the analytics schema only; nothing on restricted/audit.
        sql.SQL("GRANT USAGE ON SCHEMA commerce TO {}").format(reader),
        sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(reader),
        sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(reader, timeout),
        sql.SQL("ALTER ROLE {} SET idle_in_transaction_session_timeout = '15s'").format(reader),
        sql.SQL("ALTER ROLE {} SET search_path = commerce").format(reader),
        sql.SQL("ALTER ROLE {} CONNECTION LIMIT 20").format(reader),
        # Auditor: append and read the audit trail only.
        sql.SQL("GRANT USAGE ON SCHEMA audit TO {}").format(auditor),
        sql.SQL("GRANT INSERT, SELECT ON audit.query_runs TO {}").format(auditor),
        sql.SQL("ALTER ROLE {} SET statement_timeout = '5s'").format(auditor),
    ]
    # Column-level SELECT grants mirror the catalog's allowed columns. PII columns are simply never granted, so even
    # `SELECT *` on customers fails at the database if the validator were bypassed.
    for table in queryable_tables():
        cols = sql.SQL(", ").join(sql.Identifier(c.name) for c in table.allowed_columns)
        statements.append(
            sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(cols, sql.Identifier(table.schema, table.name), reader)
        )
    for stmt in statements:
        conn.execute(stmt)


def _revoke_existing(conn: psycopg.Connection, settings: Settings) -> None:
    """Reset role privileges in this database so re-seeding never accumulates stale grants."""
    for role in (READER_ROLE, AUDITOR_ROLE):
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(sql.Identifier(role)))
        # The audit schema survives re-seeding (commerce/restricted are recreated), so reset its grants explicitly.
        conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA audit FROM {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA audit FROM {}").format(sql.Identifier(role)))
        conn.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(
                sql.Identifier(settings.database_name), sql.Identifier(role)
            )
        )


def seed_database(settings: Settings, *, write_manifest: bool = False) -> SeedReport:
    """Generate, verify and load the dataset; provision roles. Returns what was loaded."""
    ds = generate_dataset()
    if write_manifest:
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST_PATH.write_text(manifest_json(ds))
    manifest = verify_manifest(ds)

    _ensure_database(settings)
    schema_sql = resources.files("insightsql.data").joinpath("schema.sql").read_text()
    embedded = settings.db_backend == "embedded"
    with psycopg.connect(database_url(settings, "admin")) as conn:
        with conn.transaction():
            conn.execute(schema_sql)
            _load_rows(conn, ds)
            _ensure_role(conn, READER_ROLE, None if embedded else settings.reader_password.get_secret_value())
            _ensure_role(conn, AUDITOR_ROLE, None if embedded else settings.auditor_password.get_secret_value())
            _revoke_existing(conn, settings)
            _grant_privileges(conn, settings)
        conn.execute("ANALYZE")
    return SeedReport(
        database=settings.database_name,
        row_counts=ds.row_counts(),
        sha256=str(manifest["sha256"]),
        dataset_version=str(manifest["dataset_version"]),
    )
