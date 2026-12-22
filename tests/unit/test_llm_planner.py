"""Contract tests for the live Anthropic planner using a fake client (no network, no credentials)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from insightsql.config import Settings
from insightsql.planning.base import PlannerContext, PlannerError, PriorTurn
from insightsql.planning.llm import FALLBACK_BETA, AnthropicPlanner
from insightsql.planning.prompts import OUTPUT_SCHEMA, SYSTEM_PROMPT


def payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "action": "answer",
        "metric": "net_revenue",
        "dimensions": ["category"],
        "time_start": "2026-04-01",
        "time_end": "2026-07-01",
        "time_label": "Q2 2026",
        "filters": [],
        "sort": "desc",
        "limit": None,
        "sql": None,
        "clarification_question": None,
        "clarification_options": [],
        "refusal_reason": None,
        "assumptions": [],
    }
    base.update(overrides)
    return base


def response(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0, cache_read_input_tokens=3000
        ),
    )


@dataclass
class FakeMessages:
    replies: list[Any]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, *replies: Any) -> None:
        self.messages = FakeMessages(list(replies))
        self.beta = SimpleNamespace(messages=self.messages)


def planner(client: FakeClient, **settings: Any) -> AnthropicPlanner:
    return AnthropicPlanner(Settings(mode="live", **settings), client=client)


def test_request_shape_uses_structured_output_thinking_fallbacks_and_cacheable_system() -> None:
    client = FakeClient(response(json.dumps(payload())))
    outcome = planner(client).plan(
        PlannerContext(question="Which categories had the greatest net revenue last quarter?")
    )
    call = client.messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": OUTPUT_SCHEMA}
    assert call["output_config"]["effort"] == "high"
    assert call["betas"] == [FALLBACK_BETA] and call["fallbacks"] == "default"
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "<question>" in call["messages"][0]["content"]
    assert outcome.decision.intent is not None and outcome.decision.intent.metric == "net_revenue"
    assert outcome.usage is not None and outcome.usage.input_tokens == 4000
    # (1000 + 0.05*3000) * $4/M + 200 * $20/M
    assert outcome.usage.estimated_cost_usd == pytest.approx(0.0086)


def test_fallbacks_can_be_disabled() -> None:
    client = FakeClient(response(json.dumps(payload())))
    planner(client, anthropic_enable_fallbacks=False).plan(PlannerContext(question="net revenue by category"))
    assert "fallbacks" not in client.messages.calls[0]


def test_deterministic_time_resolution_overrides_model_dates() -> None:
    wrong = payload(time_start="2026-01-01", time_end="2026-04-01", time_label="Q1 2026")
    client = FakeClient(response(json.dumps(wrong)))
    d = planner(client).plan(PlannerContext(question="net revenue by category last quarter")).decision
    assert d.intent is not None and d.intent.time_window is not None
    assert d.intent.time_window.label == "Q2 2026"
    assert any("resolver" in a for a in d.assumptions)


def test_governed_metric_drops_model_sql() -> None:
    client = FakeClient(response(json.dumps(payload(sql="SELECT 1"))))
    d = planner(client).plan(PlannerContext(question="net revenue by category")).decision
    assert d.sql is None  # governed metrics are compiled by the application


def test_custom_metric_keeps_sql_and_clarify_refuse_map() -> None:
    custom = payload(metric="custom", dimensions=[], sql="SELECT COUNT(*) FROM commerce.products")
    clarify = payload(
        action="clarify",
        metric=None,
        clarification_question="Which?",
        clarification_options=[{"label": "A", "resolved_question": "a?"}],
    )
    refuse = payload(action="refuse", metric=None, refusal_reason="No cost data.")
    client = FakeClient(*(response(json.dumps(p)) for p in (custom, clarify, refuse)))
    p = planner(client)
    assert p.plan(PlannerContext(question="how many products")).decision.sql == "SELECT COUNT(*) FROM commerce.products"
    assert p.plan(PlannerContext(question="x")).decision.action == "clarify"
    assert p.plan(PlannerContext(question="y")).decision.refusal_reason == "No cost data."


def test_follow_up_and_repair_context_are_sent() -> None:
    from insightsql.domain.models import QueryIntent

    client = FakeClient(response(json.dumps(payload())))
    ctx = PlannerContext(
        question="now by region",
        prior=PriorTurn("q", QueryIntent(metric="net_revenue")),
        repair_feedback=("Column 'x' could not be resolved",),
        previous_sql="SELECT x",
    )
    planner(client).plan(ctx)
    content = client.messages.calls[0]["messages"][0]["content"]
    assert "<prior_turn>" in content and "<errors>" in content and "SELECT x" in content


@pytest.mark.parametrize(
    ("reply", "code", "recoverable"),
    [
        (response("not json"), "invalid_model_output", True),
        (
            response(
                json.dumps(
                    payload(action="answer", metric="net_revenue", time_start="1999-01-01", time_end="2000-01-01")
                )
            ),
            "invalid_model_output",
            True,
        ),
        (response(json.dumps(payload(action="clarify", clarification_options=[]))), "invalid_model_output", True),
        (response("{}", stop_reason="refusal"), "provider_refusal", False),
        (response('{"action": "ans', stop_reason="max_tokens"), "truncated_output", True),
    ],
)
def test_bad_outputs_become_typed_planner_errors(reply: Any, code: str, recoverable: bool) -> None:
    with pytest.raises(PlannerError) as err:
        planner(FakeClient(reply)).plan(PlannerContext(question="net revenue by category in 2025"))
    assert (err.value.code, err.value.recoverable) == (code, recoverable)


def _status_error(cls: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("err", response=httpx.Response(status, request=request), body=None)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (_status_error(anthropic.AuthenticationError, 401), "provider_auth"),
        (_status_error(anthropic.RateLimitError, 429), "provider_rate_limited"),
        (_status_error(anthropic.InternalServerError, 500), "provider_error"),
        (anthropic.APITimeoutError(request=httpx.Request("POST", "https://x")), "provider_timeout"),
        (TypeError("Could not resolve authentication method."), "provider_auth"),
    ],
)
def test_provider_failures_are_not_retried_by_the_pipeline(exc: Exception, code: str) -> None:
    with pytest.raises(PlannerError) as err:
        planner(FakeClient(exc)).plan(PlannerContext(question="net revenue"))
    assert err.value.code == code and not err.value.recoverable


def test_api_key_from_dotenv_reaches_the_client(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # The SDK reads only os.environ; a key that exists only in .env must still be passed through.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY=sk-ant-test-dotenv\n")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.anthropic_api_key is not None
    assert "sk-ant-test-dotenv" not in repr(settings)
    client = AnthropicPlanner(settings)._get_client()
    assert client.api_key == "sk-ant-test-dotenv"


def test_without_a_key_the_sdk_resolves_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.anthropic_api_key is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-environ")
    assert AnthropicPlanner(settings)._get_client().api_key == "sk-ant-test-environ"


def test_prompt_is_static_and_mentions_no_pii_columns() -> None:
    assert "email" not in SYSTEM_PROMPT and "full_name" not in SYSTEM_PROMPT
    assert "2026-07-01" in SYSTEM_PROMPT


@pytest.mark.live
@pytest.mark.skipif(
    __import__("os").environ.get("INSIGHTSQL_RUN_LIVE_TESTS") != "1",
    reason="Live Anthropic test is opt-in: set INSIGHTSQL_RUN_LIVE_TESTS=1 and provide credentials (spends money).",
)
def test_live_smoke() -> None:  # pragma: no cover - requires credentials
    outcome = AnthropicPlanner(Settings(mode="live")).plan(
        PlannerContext(question="Which categories had the greatest net revenue last quarter?")
    )
    assert outcome.decision.action == "answer"
    assert outcome.decision.intent is not None and outcome.decision.intent.metric == "net_revenue"
