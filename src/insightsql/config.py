"""Runtime configuration.

All settings come from environment variables prefixed ``INSIGHTSQL_`` (or a local ``.env``). Fixture mode is the
default: it needs no credentials and makes no network calls for model work. The one unprefixed setting is
``ANTHROPIC_API_KEY``, read here only so that a key in ``.env`` reaches the client (the SDK itself reads only the
process environment). It is a ``SecretStr`` and never logged. Without it the SDK resolves credentials itself
(environment or an ``ant auth login`` profile).
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# The synthetic scenario has a fixed "today". Relative time phrases ("last quarter") resolve against it, never against
# the wall clock, so answers and evaluation results are reproducible.
SCENARIO_REFERENCE_DATE = date(2026, 7, 1)
DATA_COVERAGE_START = date(2025, 1, 1)
DATA_COVERAGE_END_EXCLUSIVE = date(2026, 7, 1)


class Settings(BaseSettings):
    """Validated application settings."""

    model_config = SettingsConfigDict(
        env_prefix="INSIGHTSQL_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    mode: Literal["fixture", "live"] = "fixture"

    # --- Database -------------------------------------------------------------------------------------------------
    db_backend: Literal["embedded", "external"] = "embedded"
    embedded_pgdata: Path = PROJECT_ROOT / ".runtime" / "pgdata"
    database_name: str = Field(default="insightsql", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    # External backend only. The admin URL is used by `insightsql seed` and never by the API process.
    admin_url: SecretStr | None = None
    reader_url: SecretStr | None = None
    auditor_url: SecretStr | None = None
    # Passwords assigned to the least-privilege roles when seeding an external server (embedded uses socket trust auth).
    reader_password: SecretStr = SecretStr("change-me-reader")
    auditor_password: SecretStr = SecretStr("change-me-auditor")

    # --- Query guardrails -----------------------------------------------------------------------------------------
    statement_timeout_ms: int = Field(default=5000, ge=100, le=60_000)
    row_cap: int = Field(default=500, ge=1, le=10_000)
    max_plan_cost: float = Field(default=500_000.0, gt=0)
    max_question_chars: int = Field(default=500, ge=20, le=4000)
    max_repairs: int = Field(default=2, ge=0, le=2)

    # --- API ------------------------------------------------------------------------------------------------------
    api_host: str = "127.0.0.1"
    api_port: int = 8103
    cors_origins: list[str] = ["http://127.0.0.1:3103", "http://localhost:3103"]

    # --- Live provider (Anthropic) --------------------------------------------------------------------------------
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY", repr=False)
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    anthropic_max_tokens: int = Field(default=16_000, ge=1024, le=64_000)
    anthropic_timeout_s: float = Field(default=90.0, gt=0, le=600)
    anthropic_max_retries: int = Field(default=2, ge=0, le=5)
    anthropic_enable_fallbacks: bool = True
    # Published list prices used only to *estimate* cost from reported token usage (USD per million tokens).
    anthropic_input_usd_per_mtok: float = 4.0
    anthropic_output_usd_per_mtok: float = 20.0
    max_estimated_cost_usd_per_run: float = Field(default=0.50, gt=0)

    @model_validator(mode="after")
    def _external_urls_required(self) -> Settings:
        if self.db_backend == "external" and (self.reader_url is None or self.auditor_url is None):
            raise ValueError("INSIGHTSQL_DB_BACKEND=external requires INSIGHTSQL_READER_URL and INSIGHTSQL_AUDITOR_URL")
        return self

    @property
    def max_planner_calls(self) -> int:
        """One initial plan plus at most ``max_repairs`` corrections."""
        return 1 + self.max_repairs


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once."""
    return Settings()
