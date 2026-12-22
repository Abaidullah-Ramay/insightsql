"""Composition root: build the pipeline and its adapters from settings.

Keeping construction here (instead of at import time) means tests can inject fakes and importing a module never opens
a database connection or creates a provider client.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial

from insightsql.adapters.connections import database_url
from insightsql.adapters.postgres import PostgresAuditStore, ReadOnlyQueryRunner
from insightsql.config import Settings
from insightsql.data.seed import MANIFEST_PATH
from insightsql.orchestration.pipeline import QuestionPipeline
from insightsql.planning.base import Planner


def dataset_version() -> str:
    manifest = json.loads(MANIFEST_PATH.read_text())
    return f"{manifest['dataset_version']}@{manifest['sha256'][:12]}"


def build_planner(settings: Settings) -> Planner:
    if settings.mode == "live":
        from insightsql.planning.llm import AnthropicPlanner

        return AnthropicPlanner.from_settings(settings)
    from insightsql.planning.fixture import FixturePlanner

    return FixturePlanner()


@dataclass
class Services:
    settings: Settings
    runner: ReadOnlyQueryRunner
    audit: PostgresAuditStore
    pipeline: QuestionPipeline


def build_services(settings: Settings, planner: Planner | None = None) -> Services:
    runner = ReadOnlyQueryRunner(
        partial(database_url, settings, "reader"),
        statement_timeout_ms=settings.statement_timeout_ms,
        row_cap=settings.row_cap,
        max_plan_cost=settings.max_plan_cost,
    )
    audit = PostgresAuditStore(partial(database_url, settings, "auditor"))
    pipeline = QuestionPipeline(
        settings, planner or build_planner(settings), runner, audit, dataset_version=dataset_version()
    )
    return Services(settings=settings, runner=runner, audit=audit, pipeline=pipeline)
