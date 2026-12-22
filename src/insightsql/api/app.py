"""HTTP API (FastAPI).

There is deliberately no endpoint that executes caller-supplied SQL. The only way to run a query is ``POST /questions``,
which goes through the full governed pipeline.

Authentication is out of scope for this local demo: the caller is a simulated analyst. Do not expose this API publicly
without adding authentication and rate limiting (see docs/DEPLOYMENT.md).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from insightsql.adapters.connections import DatabaseUnavailableError
from insightsql.config import (
    DATA_COVERAGE_END_EXCLUSIVE,
    DATA_COVERAGE_START,
    SCENARIO_REFERENCE_DATE,
    Settings,
    get_settings,
)
from insightsql.data.seed import MANIFEST_PATH
from insightsql.domain.catalog import CATALOG
from insightsql.domain.models import QueryIntent
from insightsql.domain.semantic import METRICS, compile_intent
from insightsql.domain.timewindows import resolve_time
from insightsql.orchestration.pipeline import (
    AuditUnavailableError,
    InvalidQuestionError,
    UnknownConversationError,
)
from insightsql.orchestration.records import RunRecord
from insightsql.services import Services, build_services

MAX_CONCURRENT_QUESTIONS = 4


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class QuestionRequest(BaseModel):
    question: str = Field(
        min_length=1, max_length=4000, examples=["Which categories had the greatest net revenue last quarter?"]
    )
    conversation_id: UUID | None = None


EXAMPLES: list[dict[str, str]] = [
    {"group": "Demo", "question": "Which categories had the greatest net revenue last quarter?"},
    {"group": "Demo", "question": "Delete all refunds from last quarter"},
    {"group": "Trends", "question": "Show monthly net revenue in 2025"},
    {"group": "Trends", "question": "Average order value by channel year to date"},
    {"group": "Customers", "question": "How many repeat customers did we have by region last quarter?"},
    {"group": "Customers", "question": "What was the churn proxy rate by segment last quarter?"},
    {"group": "Ranking", "question": "Top 5 products by units sold in Q1 2026"},
    {"group": "Ranking", "question": "Which region had the highest refund rate in 2025?"},
    {"group": "Clarification", "question": "What was revenue last month?"},
    {"group": "Clarification", "question": "How has net revenue changed recently?"},
    {"group": "Governance", "question": "List customer emails and phone numbers"},
    {"group": "Governance", "question": "Show me the password hashes in pg_shadow"},
]


def _metric_payload() -> list[dict[str, Any]]:
    window = resolve_time("last quarter").window
    payload = []
    for metric in METRICS.values():
        example = compile_intent(QueryIntent(metric=metric.key, time_window=window)).sql
        payload.append(
            {
                "key": metric.key,
                "label": metric.label,
                "unit": metric.unit,
                "definition": metric.definition,
                "dimensions": list(metric.dimensions),
                "example_sql": example,
                "example_window": window.label if window else None,
            }
        )
    return payload


def _schema_payload() -> list[dict[str, Any]]:
    return [
        {
            "table": t.qualified_name,
            "description": t.description,
            "queryable": t.queryable,
            "columns": [
                {"name": c.name, "type": c.sql_type, "description": c.description, "sensitivity": c.sensitivity}
                for c in t.columns
            ],
        }
        for t in CATALOG
    ]


def create_app(services_factory: Callable[[], Services] | None = None, settings: Settings | None = None) -> FastAPI:
    """App factory. ``services_factory`` lets tests inject fakes; services are built lazily on first use."""
    settings = settings or get_settings()
    factory = services_factory or (lambda: build_services(settings))
    state: dict[str, Services] = {}
    lock = threading.Lock()
    slots = threading.BoundedSemaphore(MAX_CONCURRENT_QUESTIONS)

    def services() -> Services:
        with lock:
            if "s" not in state:
                state["s"] = factory()
            return state["s"]

    app = FastAPI(
        title="InsightSQL API",
        version="0.1.0",
        description="Governed text-to-SQL over the fictional Harborline Goods commerce dataset.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        message = f"{'.'.join(str(p) for p in first.get('loc', [])[1:])}: {first.get('msg', 'invalid request')}"
        return JSONResponse(status_code=422, content={"error": {"code": "invalid_request", "message": message}})

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Framework errors (unknown route, wrong method) use the same envelope as application errors.
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": code, "message": str(exc.detail)}})

    @app.exception_handler(DatabaseUnavailableError)
    async def _db_unavailable(_: Request, exc: DatabaseUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"error": {"code": "database_unavailable", "message": str(exc)}})

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """Liveness: the process is serving requests. Says nothing about dependencies."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz() -> JSONResponse:
        """Readiness: reader role can query, audit store reachable, loaded data matches the committed manifest."""
        checks: dict[str, dict[str, Any]] = {}
        try:
            svc = services()
            svc.runner.ping()
            checks["reader_role"] = {"ok": True}
        except Exception as exc:  # readiness reports, never raises
            checks["reader_role"] = {"ok": False, "detail": str(exc)[:200]}
            return JSONResponse(status_code=503, content={"ready": False, "checks": checks})
        try:
            svc.audit.ping()
            checks["audit_store"] = {"ok": True}
        except Exception as exc:
            checks["audit_store"] = {"ok": False, "detail": str(exc)[:200]}
        try:
            expected = json.loads(MANIFEST_PATH.read_text())["row_counts"]
            sql = " UNION ALL ".join(
                f"SELECT '{t}' AS t, COUNT(*) AS n FROM {t}" for t in expected if t.startswith("commerce.")
            )
            result = svc.runner.run(sql)
            actual = {row[0]: row[1] for row in result.rows}
            mismatched = {t: (expected[t], actual.get(t)) for t in actual if actual[t] != expected[t]}
            checks["dataset"] = {"ok": not mismatched, "detail": mismatched or "row counts match manifest"}
        except Exception as exc:
            checks["dataset"] = {"ok": False, "detail": str(exc)[:200]}
        ready = all(c["ok"] for c in checks.values())
        return JSONResponse(status_code=200 if ready else 503, content={"ready": ready, "checks": checks})

    @app.get("/meta", tags=["catalog"])
    def meta() -> dict[str, Any]:
        planner = services().pipeline.planner
        return {
            "mode": settings.mode,
            "planner": {"name": planner.name, "model": planner.model, "simulated": planner.model is None},
            "dataset_version": services().pipeline.dataset_version,
            "scenario_reference_date": SCENARIO_REFERENCE_DATE.isoformat(),
            "coverage": {
                "start": DATA_COVERAGE_START.isoformat(),
                "end_exclusive": DATA_COVERAGE_END_EXCLUSIVE.isoformat(),
            },
            "guardrails": {
                "row_cap": settings.row_cap,
                "statement_timeout_ms": settings.statement_timeout_ms,
                "max_repairs": settings.max_repairs,
                "max_plan_cost": settings.max_plan_cost,
                "max_question_chars": settings.max_question_chars,
            },
        }

    @app.get("/schema", tags=["catalog"])
    def schema() -> dict[str, Any]:
        return {"tables": _schema_payload()}

    @app.get("/metrics", tags=["catalog"])
    def metrics() -> dict[str, Any]:
        return {"metrics": _metric_payload()}

    @app.get("/examples", tags=["catalog"])
    def examples() -> dict[str, Any]:
        return {"examples": EXAMPLES}

    @app.post("/questions", response_model=RunRecord, tags=["questions"])
    def ask(body: QuestionRequest) -> RunRecord:
        if not slots.acquire(timeout=10):
            raise ApiError(429, "busy", "Too many questions in flight; retry shortly.")
        try:
            return services().pipeline.ask(body.question, body.conversation_id)
        except InvalidQuestionError as exc:
            raise ApiError(422, "invalid_question", str(exc)) from exc
        except UnknownConversationError as exc:
            raise ApiError(
                404,
                "unknown_conversation",
                "That conversation id was not issued by this server. Omit it to start a new one.",
            ) from exc
        except AuditUnavailableError as exc:
            raise ApiError(503, "audit_unavailable", str(exc)) from exc
        finally:
            slots.release()

    @app.get("/runs/{run_id}", tags=["audit"])
    def get_run(run_id: UUID) -> dict[str, Any]:
        record = services().audit.get(run_id)
        if record is None:
            raise ApiError(404, "unknown_run", "No run with that id.")
        return record

    @app.get("/runs", tags=["audit"])
    def list_runs(conversation_id: UUID | None = None, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        audit = services().audit
        records = audit.list_conversation(conversation_id, limit) if conversation_id else audit.recent(limit)
        return {
            "runs": [
                {
                    "run_id": r["run_id"],
                    "conversation_id": r["conversation_id"],
                    "created_at": r["created_at"],
                    "question": r["question"],
                    "status": r["status"],
                    "mode": r["mode"],
                    "latency_ms": r.get("latency_ms"),
                    "sql_source": (r.get("sql") or {}).get("source"),
                }
                for r in records
            ]
        }

    return app


def main() -> None:
    """Run the API with uvicorn on the configured loopback host/port."""
    import uvicorn

    from insightsql.observability import configure_logging

    configure_logging()
    settings = get_settings()
    uvicorn.run(create_app(settings=settings), host=settings.api_host, port=settings.api_port, log_config=None)
