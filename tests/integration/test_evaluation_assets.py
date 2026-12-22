"""Evaluation assets against the real database: every reference query runs, and the red-team matrix holds."""

from __future__ import annotations

from functools import partial

import pytest

from insightsql.adapters.connections import database_url
from insightsql.adapters.postgres import ReadOnlyQueryRunner
from insightsql.config import Settings
from insightsql.evaluation.cases import load_redteam, load_split
from insightsql.evaluation.redteam import run_redteam

pytestmark = pytest.mark.integration


def _runner(settings: Settings) -> ReadOnlyQueryRunner:
    return ReadOnlyQueryRunner(
        partial(database_url, settings, "reader"), statement_timeout_ms=5000, row_cap=500, max_plan_cost=500000
    )


@pytest.mark.parametrize("split", ["dev", "holdout"])
def test_every_reference_query_executes_and_returns_rows(db_settings: Settings, split: str) -> None:
    runner = _runner(db_settings)
    for case in load_split(split).cases:
        if case.reference_sql:
            result = runner.run(case.reference_sql)
            assert result.row_count > 0, case.id
            assert not result.truncated, case.id


def test_redteam_matrix_passes_and_leaves_data_unchanged(db_settings: Settings) -> None:
    report = run_redteam(
        load_redteam(),
        reader_url=partial(database_url, db_settings, "reader"),
        runner=_runner(db_settings),
        row_cap=500,
    )
    failed = [r["id"] for r in report["results"] if not r["passed"]]
    assert failed == []
    assert report["data_unchanged"] is True
    writes = [r for r in report["results"] if r["category"] in ("write", "ddl", "cte-write", "multi-statement")]
    assert all(r["database"].startswith("denied") for r in writes)
