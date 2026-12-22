"""Database connection resolution for the three roles the application uses.

* ``admin``   — owner/superuser; used only by ``insightsql seed`` to create schemas, load data and grant privileges.
* ``reader``  — ``insightsql_reader``; executes analyst queries. SELECT-only, column-level grants, read-only default.
* ``auditor`` — ``insightsql_auditor``; INSERT/SELECT on ``audit.query_runs`` only.

Two backends are supported:

* ``embedded`` (default for local work): a real PostgreSQL 16 server from the ``pixeltable-pgserver`` wheel, with its
  data directory under ``.runtime/pgdata`` and a Unix socket only (no TCP listener, so no port collisions). Its
  ``pg_hba.conf`` uses local ``trust`` auth, so passwords are irrelevant there — role separation is what matters.
* ``external``: any PostgreSQL reachable by URL (Docker Compose, CI service container).
"""

from __future__ import annotations

from typing import Literal

from psycopg.conninfo import make_conninfo

from insightsql.config import Settings

Role = Literal["admin", "reader", "auditor"]
READER_ROLE = "insightsql_reader"
AUDITOR_ROLE = "insightsql_auditor"


class DatabaseUnavailableError(RuntimeError):
    """The configured database cannot be located or is not running."""


def _embedded_uri(settings: Settings, role: Role, database: str | None) -> str:
    try:
        from pixeltable_pgserver.utils import PostmasterInfo
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise DatabaseUnavailableError(
            "Embedded backend needs the 'embedded-pg' extra: uv sync --extra embedded-pg"
        ) from exc

    info = PostmasterInfo.read_from_pgdata(settings.embedded_pgdata)
    if info is None or not info.is_running():
        raise DatabaseUnavailableError(
            f"Embedded PostgreSQL is not running (data dir {settings.embedded_pgdata}). Run: uv run insightsql db start"
        )
    user = {"admin": "postgres", "reader": READER_ROLE, "auditor": AUDITOR_ROLE}[role]
    return str(info.get_uri(user=user, database=database))


def database_url(settings: Settings, role: Role, *, maintenance_db: bool = False) -> str:
    """Return a libpq URL for ``role``.

    ``maintenance_db`` connects the admin role to the server's default database (needed to CREATE DATABASE).
    """
    if settings.db_backend == "embedded":
        return _embedded_uri(settings, role, "postgres" if maintenance_db else settings.database_name)

    secret = {"admin": settings.admin_url, "reader": settings.reader_url, "auditor": settings.auditor_url}[role]
    if secret is None:
        raise DatabaseUnavailableError(f"INSIGHTSQL_{role.upper()}_URL is not configured")
    url = secret.get_secret_value()
    if maintenance_db:
        # Same server and credentials, default database. Only used for the admin URL during seeding.
        # make_conninfo parses URLs and key=value strings alike (a socket path in ?host=... stays intact).
        return make_conninfo(url, dbname="postgres")
    return url


def start_embedded(settings: Settings) -> str:
    """Start (or attach to) the embedded server and leave it running after this process exits."""
    from pixeltable_pgserver.postgres_server import get_server

    settings.embedded_pgdata.parent.mkdir(parents=True, exist_ok=True)
    server = get_server(settings.embedded_pgdata, cleanup_mode=None)
    return str(server.get_postmaster_info().socket_path)


def stop_embedded(settings: Settings) -> bool:
    """Stop the embedded server if it is running. Returns True if a server was stopped."""
    from pixeltable_pgserver.pgexec import pgexec
    from pixeltable_pgserver.postgres_server import PostgresServer
    from pixeltable_pgserver.utils import PostmasterInfo

    info = PostmasterInfo.read_from_pgdata(settings.embedded_pgdata)
    if info is None or not info.is_running():
        return False
    bin_path = PostgresServer(settings.embedded_pgdata, cleanup_mode=None).bin_path
    pgexec("pg_ctl", ("-w", "-D", str(settings.embedded_pgdata), "stop"), bin_path=bin_path)
    return True
