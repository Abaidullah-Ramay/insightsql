# Deployment and operations

**Status:** InsightSQL has **not** been deployed anywhere. Here is what has been verified:

- Locally (macOS, embedded PostgreSQL 16): the API, the UI in development and production builds, the Next.js standalone server, and the external-database code path.
- Docker Compose (Docker 29.4, password-authenticated `postgres:16-alpine`): all three images build. The stack comes up healthy (db → seed exits 0 → api readiness check → ui). `scripts/smoke.py --ui` passes against the containers. Both app containers run as non-root (api uid 10001, ui `node`). A second `docker compose up` re-runs the seed and the audit log keeps its runs. Image sizes: api/seed 441 MB, ui 287 MB.
- GitHub Actions on `main` passes (password-authenticated `postgres:16` service): 195 passed, 1 skipped; dev 40/42 and holdout 18/20 in fixture mode; red team 28/28. These match the local runs.

## Runtime requirements

| Component | Requirement |
|---|---|
| API | Python 3.12 (tested; `pyproject.toml` allows <3.14), dependencies locked in `uv.lock`. Memory use not yet profiled |
| UI | Node.js ≥ 20.9 (built and tested with Node 26; the container uses Node 24 LTS) |
| Database | PostgreSQL 16. The seeding account needs `CREATEDB` (or a pre-created database it owns) and `CREATEROLE` |
| Network | API → PostgreSQL. UI server → API. In live mode only: API → `api.anthropic.com` (HTTPS) |

## Option A: Docker Compose (single host)

```bash
cp .env.example .env          # set POSTGRES_PASSWORD, INSIGHTSQL_READER_PASSWORD, INSIGHTSQL_AUDITOR_PASSWORD
docker compose up --build     # db -> seed (one-shot) -> api -> ui
open http://127.0.0.1:3103
```

- `seed` is the only service with the admin URL. It is idempotent: it rebuilds the synthetic data schemas, keeps `audit.query_runs`, and resets role grants. It exits after loading, and `api` starts only after it succeeds.
- Ports are published on `127.0.0.1` only. The images run as non-root users (`uid 10001` for the API, `node` for the UI).
- Health: the API image's `HEALTHCHECK` probes `/healthz` (liveness). Compose overrides it with `/readyz` (readiness: reader role, audit store, dataset row counts against the manifest), and `ui` waits for that.
- Live mode: set `INSIGHTSQL_MODE=live` and `ANTHROPIC_API_KEY` in `.env`. These calls cost money; see the cost controls below.

## Option B: Separate services

1. Provision PostgreSQL 16. Run the seed once with admin credentials:
   `INSIGHTSQL_DB_BACKEND=external INSIGHTSQL_ADMIN_URL=... INSIGHTSQL_READER_PASSWORD=... INSIGHTSQL_AUDITOR_PASSWORD=... uv run insightsql seed`
2. Run the API with **only** `INSIGHTSQL_READER_URL` and `INSIGHTSQL_AUDITOR_URL`, never the admin URL. Set `INSIGHTSQL_API_HOST=0.0.0.0` only behind a reverse proxy or a private network.
3. Run the UI (`npm ci && npm run build && npm run start`, or the container) with `INSIGHTSQL_API_URL` pointing at the API. The browser talks only to the UI server, which proxies an allowlist of API routes.

## Before any public exposure (required, not implemented)

- **Authentication and authorization.** There is none. Every visitor shares one audit log and can see every run. Put the UI behind SSO or an authenticating proxy, and scope `/runs` per user.
- **Rate limiting** per user or IP. The built-in limit is 4 concurrent questions per API process.
- **TLS** at the proxy, and `sslmode=require` in database URLs.
- **Secrets** in a secret manager, not `.env`. Rotate the reader and auditor passwords by re-running `insightsql seed` with new values.

## Configuration reference

All settings use the `INSIGHTSQL_` prefix (`src/insightsql/config.py`). [`.env.example`](../.env.example) lists every variable with placeholder values. The ones operators change most often:

| Variable | Default | Notes |
|---|---|---|
| `INSIGHTSQL_MODE` | `fixture` | `live` enables the Anthropic planner |
| `INSIGHTSQL_DB_BACKEND` | `embedded` | `external` for Compose, CI or a managed PostgreSQL |
| `INSIGHTSQL_READER_URL`, `INSIGHTSQL_AUDITOR_URL` | none | required when external |
| `INSIGHTSQL_ADMIN_URL` | none | seed job only |
| `INSIGHTSQL_STATEMENT_TIMEOUT_MS`, `INSIGHTSQL_ROW_CAP`, `INSIGHTSQL_MAX_PLAN_COST` | 5000, 500, 500000 | query guardrails |
| `INSIGHTSQL_ANTHROPIC_MODEL` | `claude-opus-5-5` | live mode |
| `INSIGHTSQL_MAX_ESTIMATED_COST_USD_PER_RUN` | 0.50 | stops a question whose estimated spend exceeds it |
| `INSIGHTSQL_API_URL` (UI) | `http://127.0.0.1:8103` | read by the Next.js server at runtime |

## Cost controls (live mode)

- Per question: at most 3 model calls (1 plan + 2 repairs), `max_tokens` 16,000, a 90 s timeout, 2 SDK retries, and a stop when the estimated cost exceeds `INSIGHTSQL_MAX_ESTIMATED_COST_USD_PER_RUN`.
- Evaluation: `insightsql eval` in live mode refuses to start without `--confirm-spend` and stops at `--max-cost-usd` (default $2.00).
- Cost figures are **estimates** from reported token usage and configured list prices. Check the provider console for actual billing.

## Observability

- JSON logs on stdout: one structured event per run (run id, status, mode, latency, planner calls, step statuses). Secrets, URL passwords and email addresses are redacted.
- The audit table `audit.query_runs` holds the full record of every question, including blocked ones. Back it up like any operational table. Re-seeding keeps it.
- No hosted tracing or telemetry is sent. Next.js telemetry is disabled in the container.

## Upgrades and rollback

- **Application:** tag images per release and roll back by redeploying the previous tag. The API holds no session state; conversations continue from the audit table.
- **Dataset:** the seed verifies the generator output against the committed manifest hash, so an unintended data change fails loudly (`DatasetDriftError`). An intended change needs `insightsql seed --write-manifest` and a new dataset version.
- **Schema:** the analytics schemas are rebuilt on every seed. The audit table is created only if missing, so a change to the audit schema needs an explicit migration (there is no migration tool yet).

## Troubleshooting

| Symptom | Check |
|---|---|
| UI banner “Could not load the workspace” | Is the API reachable from the UI server? `curl $INSIGHTSQL_API_URL/healthz` |
| `/readyz` → `ready: false`, `dataset` failing | The database was not seeded, or was seeded with a different dataset version. Run `insightsql seed` |
| `503 audit_unavailable` | The auditor role can't write. Check `INSIGHTSQL_AUDITOR_URL` and re-run the seed to restore grants |
| Live mode `provider_auth` | No credentials. Run `ant auth login` or set `ANTHROPIC_API_KEY` |
| Embedded server won't start | `uv run insightsql db status`. Data lives in `.runtime/pgdata`; deleting that directory resets the local database |
