"""Shared fixtures.

Integration tests need PostgreSQL. Locally they use the embedded server (started on demand) with a dedicated
``insightsql_test`` database; in CI set ``INSIGHTSQL_DB_BACKEND=external`` plus the role URLs of a disposable server.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from insightsql.config import Settings
from insightsql.domain.results import ExecutionResult, ResultColumn


@pytest.fixture(scope="session")
def db_settings() -> Settings:
    """Settings pointing at a seeded test database; skips integration tests if none can be provided."""
    settings = Settings()
    if settings.db_backend == "embedded":
        try:
            from insightsql.adapters.connections import start_embedded
        except ImportError:  # pragma: no cover
            pytest.skip("embedded-pg extra not installed")
        try:
            start_embedded(settings)
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"embedded PostgreSQL could not start: {exc}")
        settings = settings.model_copy(update={"database_name": "insightsql_test"})
    elif not os.environ.get("INSIGHTSQL_ADMIN_URL"):
        pytest.skip("external backend configured without INSIGHTSQL_ADMIN_URL")

    from insightsql.data.seed import seed_database

    seed_database(settings)
    return settings


@dataclass
class FakeRunner:
    """Stands in for ReadOnlyQueryRunner in pipeline unit tests."""

    result: ExecutionResult | None = None
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    def run(self, query: str) -> ExecutionResult:
        self.calls.append(query)
        if self.error:
            raise self.error
        return self.result or ExecutionResult(
            columns=[ResultColumn("category", "text"), ResultColumn("net_revenue", "number")],
            rows=[["Outdoor", 100.0], ["Books", 50.0]],
            row_count=2,
            truncated=False,
            elapsed_ms=1.0,
            plan_cost=10.0,
        )

    def ping(self) -> None:
        return None


@pytest.fixture
def fake_runner() -> Iterator[FakeRunner]:
    yield FakeRunner()


def fixture_settings(**overrides: Any) -> Settings:
    return Settings(mode="fixture", **overrides)
