# InsightSQL API image (also used for the one-shot seed job in compose.yaml).
# Uses the external PostgreSQL backend; the embedded-pg extra is not installed.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY data ./data
RUN uv sync --frozen --no-dev

RUN useradd --system --uid 10001 --no-create-home insightsql
USER 10001

ENV PATH="/app/.venv/bin:${PATH}" \
    INSIGHTSQL_API_HOST=0.0.0.0 \
    INSIGHTSQL_API_PORT=8103 \
    INSIGHTSQL_DB_BACKEND=external

EXPOSE 8103

# Liveness only; compose.yaml uses /readyz (database + audit store + dataset checks) for readiness.
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8103/healthz', timeout=3).status == 200 else 1)"]

CMD ["insightsql", "serve"]
