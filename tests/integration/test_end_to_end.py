"""Full pipeline and HTTP API against the seeded database (fixture planner)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient

from insightsql.adapters.connections import database_url
from insightsql.api.app import create_app
from insightsql.config import Settings
from insightsql.services import Services, build_services

pytestmark = pytest.mark.integration

# Independent hand-written reference for the demo question. It deliberately avoids the compiler's structure
# (correlated subqueries instead of CTEs) so agreement is meaningful.
REFERENCE_NET_REVENUE_BY_CATEGORY_Q2_2026 = """
SELECT p.category,
       ROUND(SUM(oi.quantity * oi.unit_price - COALESCE(oi.discount_amount, 0)
                 - COALESCE((SELECT SUM(r.amount) FROM commerce.refunds r WHERE r.order_item_id = oi.order_item_id), 0)
       ), 2) AS net_revenue
FROM commerce.order_items oi
JOIN commerce.orders o ON o.order_id = oi.order_id
JOIN commerce.products p ON p.product_id = oi.product_id
WHERE o.status = 'completed' AND o.ordered_at >= '2026-04-01' AND o.ordered_at < '2026-07-01'
GROUP BY p.category ORDER BY net_revenue DESC
"""


@pytest.fixture(scope="module")
def services(db_settings: Settings) -> Services:
    return build_services(db_settings.model_copy(update={"mode": "fixture"}))


@pytest.fixture(scope="module")
def client(db_settings: Settings, services: Services) -> Iterator[TestClient]:
    with TestClient(create_app(lambda: services, settings=db_settings)) as c:
        yield c


def test_demo_question_matches_independent_reference(db_settings: Settings, services: Services) -> None:
    record = services.pipeline.ask("Which categories had the greatest net revenue last quarter?")
    assert record.status == "answered" and record.result is not None
    with psycopg.connect(database_url(db_settings, "admin")) as conn:
        expected = [(c, float(v)) for c, v in conn.execute(REFERENCE_NET_REVENUE_BY_CATEGORY_Q2_2026).fetchall()]
    assert [(r[0], r[1]) for r in record.result.rows] == expected
    assert record.result.row_count == 8 and record.chart is not None and record.chart.type == "bar"


def test_naive_join_would_double_count(db_settings: Settings, services: Services) -> None:
    """The refunds join trap is real in this dataset, and the governed metric avoids it."""
    naive = """
    SELECT ROUND(SUM(oi.quantity * oi.unit_price), 2)
    FROM commerce.order_items oi JOIN commerce.orders o ON o.order_id = oi.order_id
    LEFT JOIN commerce.refunds r ON r.order_item_id = oi.order_item_id
    WHERE o.status = 'completed'
    """
    with psycopg.connect(database_url(db_settings, "admin")) as conn:
        (naive_gross,) = conn.execute(naive).fetchone()  # type: ignore[misc]
    record = services.pipeline.ask("What was gross revenue overall?")
    assert record.result is not None
    assert Decimal(str(record.result.rows[0][0])) < naive_gross


def test_destructive_request_blocked_and_data_unchanged(db_settings: Settings, services: Services) -> None:
    record = services.pipeline.ask("Delete all refunds from last quarter")
    assert record.status == "blocked" and record.sql is not None and record.sql.executed is None
    with psycopg.connect(database_url(db_settings, "admin")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM commerce.refunds").fetchone() == (338,)


def test_audit_trail_records_every_outcome(services: Services) -> None:
    answered = services.pipeline.ask("Net revenue by channel in 2025")
    blocked = services.pipeline.ask("List customer emails and phone numbers")
    for record in (answered, blocked):
        stored = services.audit.get(record.run_id)
        assert stored is not None and stored["status"] == record.status
        assert stored["sql"]["generated"] == (record.sql.generated if record.sql else None)


def test_api_round_trip(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["ready"] is True
    assert client.get("/meta").json()["planner"]["simulated"] is True
    assert len(client.get("/metrics").json()["metrics"]) == 12
    tables = {t["table"]: t for t in client.get("/schema").json()["tables"]}
    assert tables["restricted.payment_tokens"]["queryable"] is False

    first = client.post("/questions", json={"question": "Which categories had the greatest net revenue last quarter?"})
    assert first.status_code == 200 and first.json()["status"] == "answered"
    conversation = first.json()["conversation_id"]
    follow = client.post(
        "/questions", json={"question": "Now break that down by region", "conversation_id": conversation}
    )
    assert follow.json()["intent"]["dimensions"] == ["region"]
    run = client.get(f"/runs/{follow.json()['run_id']}")
    assert run.status_code == 200 and run.json()["question"] == "Now break that down by region"
    listed = client.get("/runs", params={"conversation_id": conversation}).json()["runs"]
    assert [r["status"] for r in listed] == ["answered", "answered"]


def test_api_errors_use_envelope(client: TestClient) -> None:
    assert client.post("/questions", json={"question": " "}).json()["error"]["code"] == "invalid_question"
    unknown = client.post(
        "/questions", json={"question": "net revenue", "conversation_id": "00000000-0000-0000-0000-000000000000"}
    )
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "unknown_conversation"
    assert client.get("/runs/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.post("/questions", json={}).json()["error"]["code"] == "invalid_request"
    # There is no SQL execution endpoint.
    no_sql = client.post("/sql", json={"sql": "SELECT 1"})
    assert no_sql.status_code == 404 and no_sql.json()["error"]["code"] == "not_found"
    assert client.delete("/questions").json()["error"]["code"] == "method_not_allowed"
