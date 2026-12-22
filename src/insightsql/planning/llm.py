"""Live planner backed by the Anthropic Messages API.

Bounded by construction: one request per planning attempt (the pipeline allows at most ``1 + max_repairs`` attempts),
an SDK timeout and retry cap, a ``max_tokens`` ceiling and a per-run estimated-cost budget enforced by the pipeline.
The response must match a strict JSON schema; it is then validated again as a Pydantic ``PlannerDecision``.
"""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any

import anthropic
from pydantic import ValidationError

from insightsql.config import Settings
from insightsql.domain.models import (
    Clarification,
    ClarificationOption,
    Filter,
    PlannerDecision,
    QueryIntent,
    TimeWindow,
)
from insightsql.domain.timewindows import resolve_time
from insightsql.planning.base import PlannerContext, PlannerError, PlannerOutcome, TokenUsage
from insightsql.planning.prompts import OUTPUT_SCHEMA, SYSTEM_PROMPT, build_user_message

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_DATE_BOUNDS = (date(2020, 1, 1), date(2030, 12, 31))


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    parsed = date.fromisoformat(value)
    if not _DATE_BOUNDS[0] <= parsed <= _DATE_BOUNDS[1]:
        raise ValueError(f"date {value} outside plausible range")
    return parsed


def decision_from_payload(payload: dict[str, Any], question: str, *, is_follow_up: bool) -> PlannerDecision:
    """Map the model's flat JSON into a validated ``PlannerDecision``.

    Explicit time phrases in a fresh question are resolved by deterministic code and take precedence over the model's
    dates, so "last quarter" always means the same window regardless of the model.
    """
    action = payload["action"]
    assumptions = [str(a) for a in payload.get("assumptions") or []][:8]
    if action == "clarify":
        options = [
            ClarificationOption(label=o["label"], resolved_question=o["resolved_question"])
            for o in payload.get("clarification_options") or []
        ]
        return PlannerDecision(
            action="clarify",
            assumptions=assumptions,
            clarification=Clarification(
                question=payload.get("clarification_question") or "Could you clarify the question?", options=options
            ),
        )
    if action == "refuse":
        return PlannerDecision(
            action="refuse", refusal_reason=payload.get("refusal_reason") or "Out of scope.", assumptions=assumptions
        )

    window: TimeWindow | None = None
    start, end = _parse_date(payload.get("time_start")), _parse_date(payload.get("time_end"))
    if start and end:
        window = TimeWindow(start=start, end=end, label=(payload.get("time_label") or f"{start} to {end}")[:80])
    deterministic = None if is_follow_up else resolve_time(question).window
    if deterministic is not None:
        if window is not None and (window.start, window.end) != (deterministic.start, deterministic.end):
            assumptions.append(f"Time window set by the application's resolver to {deterministic.label}.")
        window = deterministic
    intent = QueryIntent(
        metric=payload.get("metric") or "custom",
        dimensions=list(payload.get("dimensions") or [])[:2],
        time_window=window,
        filters=[
            Filter(dimension=f["dimension"], values=f["values"])
            for f in payload.get("filters") or []
            if f.get("values")
        ],
        sort=payload.get("sort"),
        limit=payload.get("limit"),
    )
    sql = payload.get("sql") if intent.metric == "custom" else None
    return PlannerDecision(action="answer", intent=intent, sql=sql, assumptions=assumptions)


class AnthropicPlanner:
    """Plans with Claude. The client is injectable so contract tests run without network or credentials."""

    name = "anthropic-messages"
    supports_repair = True

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client
        self.model: str | None = settings.anthropic_model

    @classmethod
    def from_settings(cls, settings: Settings) -> AnthropicPlanner:
        return cls(settings)

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                # An explicit key (environment or .env) wins; otherwise the SDK resolves credentials itself,
                # including an `ant auth login` profile.
                key = self._settings.anthropic_api_key
                self._client = anthropic.Anthropic(
                    timeout=self._settings.anthropic_timeout_s,
                    max_retries=self._settings.anthropic_max_retries,
                    api_key=key.get_secret_value() if key is not None else None,
                )
            except anthropic.AnthropicError as exc:
                raise PlannerError(
                    "provider_config",
                    f"Could not create the Anthropic client: {exc}. Set ANTHROPIC_API_KEY or run `ant auth login`.",
                    recoverable=False,
                ) from exc
        return self._client

    def _usage(self, response: Any) -> TokenUsage:
        u = getattr(response, "usage", None)
        cached_write = getattr(u, "cache_creation_input_tokens", 0) or 0
        cached_read = getattr(u, "cache_read_input_tokens", 0) or 0
        inp = getattr(u, "input_tokens", 0) or 0
        out = getattr(u, "output_tokens", 0) or 0
        s = self._settings
        # Estimate only: cache writes bill at ~1.25x and cache reads at ~0.05x the base input price.
        cost = (
            (inp + 1.25 * cached_write + 0.05 * cached_read) * s.anthropic_input_usd_per_mtok
            + out * s.anthropic_output_usd_per_mtok
        ) / 1_000_000
        return TokenUsage(
            input_tokens=inp + cached_write + cached_read, output_tokens=out, estimated_cost_usd=round(cost, 6)
        )

    def _request(self, ctx: PlannerContext) -> Any:
        s = self._settings
        kwargs: dict[str, Any] = {
            "model": s.anthropic_model,
            "max_tokens": s.anthropic_max_tokens,
            "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": build_user_message(ctx)}],
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": s.anthropic_effort, "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        }
        client = self._get_client()
        if s.anthropic_enable_fallbacks:
            # Server-side refusal fallback: on a policy decline the API retries on a fallback model in the same call.
            return client.beta.messages.create(**kwargs, betas=[FALLBACK_BETA], fallbacks="default")
        return client.messages.create(**kwargs)

    def plan(self, ctx: PlannerContext) -> PlannerOutcome:
        started = time.perf_counter()
        try:
            response = self._request(ctx)
        except TypeError as exc:
            # The SDK raises TypeError before any network call when no credential can be resolved.
            if "authentication" not in str(exc).lower():
                raise
            raise PlannerError(
                "provider_auth",
                "Live mode needs Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`.",
                recoverable=False,
            ) from exc
        except anthropic.AuthenticationError as exc:
            raise PlannerError(
                "provider_auth",
                "Live mode needs Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`.",
                recoverable=False,
            ) from exc
        except anthropic.PermissionDeniedError as exc:
            raise PlannerError(
                "provider_permission", "The Anthropic credential lacks permission for this model.", recoverable=False
            ) from exc
        except anthropic.NotFoundError as exc:
            raise PlannerError(
                "provider_model", f"Model '{self._settings.anthropic_model}' was not found.", recoverable=False
            ) from exc
        except anthropic.RateLimitError as exc:
            raise PlannerError(
                "provider_rate_limited",
                "The model provider is rate limiting requests (after SDK retries). Try again shortly.",
                recoverable=False,
            ) from exc
        except anthropic.APITimeoutError as exc:
            raise PlannerError(
                "provider_timeout", "The model provider timed out (after SDK retries).", recoverable=False
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise PlannerError(
                "provider_unreachable", "Could not reach the model provider.", recoverable=False
            ) from exc
        except anthropic.APIStatusError as exc:
            raise PlannerError(
                "provider_error", f"Model provider error (HTTP {exc.status_code}).", recoverable=False
            ) from exc

        usage = self._usage(response)
        latency = round((time.perf_counter() - started) * 1000, 1)
        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":
            raise PlannerError("provider_refusal", "The model declined this request.", recoverable=False, usage=usage)
        if stop == "max_tokens":
            raise PlannerError(
                "truncated_output", "The model output hit max_tokens before completing.", recoverable=True, usage=usage
            )
        text = "".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text")
        try:
            payload = json.loads(text)
            decision = decision_from_payload(payload, ctx.question, is_follow_up=ctx.prior is not None)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, ValidationError) as exc:
            raise PlannerError(
                "invalid_model_output",
                f"Model output did not match the plan schema: {str(exc).splitlines()[0][:200]}",
                recoverable=True,
                usage=usage,
            ) from exc
        return PlannerOutcome(
            decision=decision,
            latency_ms=latency,
            usage=usage,
            notes=[f"model={getattr(response, 'model', self._settings.anthropic_model)}"],
        )
