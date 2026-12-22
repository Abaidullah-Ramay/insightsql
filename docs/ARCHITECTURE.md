# Architecture — InsightSQL

This document describes the system as built. The original design brief is kept unchanged in the [appendix](#appendix-original-design-brief). Where the implementation departs from it, the reason is recorded under [Decisions](#decisions-and-deviations-from-the-brief).

## Components and trust boundaries

```mermaid
flowchart LR
  subgraph Browser["Browser (untrusted input)"]
    UI["Next.js page<br/>question composer, run cards,<br/>charts, audit log"]
  end

  subgraph Next["Next.js server :3103"]
    Proxy["/api/* proxy<br/>allowlisted GET routes + POST /questions<br/>8 KB body cap, 120 s timeout"]
  end

  subgraph API["FastAPI :8103 (Python)"]
    Routes["Routes<br/>/questions /runs /schema /metrics<br/>/examples /meta /healthz /readyz<br/>(no raw-SQL endpoint)"]
    subgraph Pipeline["QuestionPipeline (bounded, code-routed)"]
      Guards["Guards<br/>raw SQL, out of scope,<br/>ambiguous measure / time"]
      Planner{{"Planner"}}
      Compiler["Semantic compiler<br/>12 governed metrics"]
      Policy["SQL policy<br/>sqlglot AST allowlist,<br/>qualify, row cap"]
      Runner["Read-only runner<br/>READ ONLY txn, SET LOCAL timeout,<br/>EXPLAIN cost guard"]
      Explain["Checks + narrative<br/>chart choice, warnings,<br/>numbers only from rows"]
    end
  end

  Fixture["Fixture planner<br/>(deterministic rules, no network)"]
  LLM["Anthropic Messages API<br/>(live mode only)"]

  subgraph PG["PostgreSQL 16"]
    Commerce[("commerce.*<br/>synthetic data")]
    Restricted[("restricted.*<br/>no grants")]
    Audit[("audit.query_runs")]
  end

  UI -->|same-origin fetch| Proxy --> Routes --> Guards --> Planner
  Planner -.->|fixture| Fixture
  Planner -.->|"live: question, prior intent,<br/>failed SQL + errors (no rows)"| LLM
  Planner -->|"intent (governed metric)"| Compiler --> Policy
  Planner -->|"SQL (metric = custom)"| Policy
  Policy -->|validated, qualified, capped SQL| Runner
  Policy -.->|"recoverable issue: repair (≤2)"| Planner
  Runner -->|"insightsql_reader role<br/>SELECT on granted columns only"| Commerce
  Runner --> Explain --> Routes
  Routes -->|"insightsql_auditor role<br/>INSERT/SELECT audit only"| Audit
```

Three trust boundaries matter. **User text**, **model output** and **SQL** are all treated as untrusted: user text by the guards and planner, model output by schema validation and the SQL policy, and SQL by the policy plus the database role. Routing, permissions and limits are decided in application code. No prompt can widen what the reader role is granted.

## Request flow (`POST /questions`)

1. **Normalize.** Strip control characters, reject an empty question or one over 500 characters (`422 invalid_question`). A `conversation_id` must be one the server issued earlier (`404 unknown_conversation`). The previous answered turn is loaded from the audit store, so the client can't inject fake history.
2. **Guards** (`planning/guards.py`). Deterministic rules run before any planner call: pasted SQL is refused, out-of-scope requests (forecasts, profit and margin, inventory, weather…) are refused, and an ambiguous measure (“revenue”, “how many customers”), a ranking without a measure, or a vague time phrase (“recently”) gets a clarification with ready-made resolved questions.
3. **Plan.** The planner returns a `PlannerDecision`: `answer` with a `QueryIntent` (metric, at most 2 dimensions, time window, filters, sort, limit), `clarify` or `refuse`. In live mode the model's JSON is constrained by a JSON schema and validated again with Pydantic. Time phrases are resolved by code against the fixed scenario date, and the code's resolution overrides the model's dates.
4. **Build SQL.** For a governed metric, the application compiles SQL from the metric registry (`domain/semantic.py`), so a model can't redefine “net revenue”. Only `metric: "custom"` uses SQL written by the model.
5. **Validate** (`domain/sql_policy.py`). One statement, `SELECT` only, allowlisted tables, columns and functions, no system schemas, no clock functions. The SQL is qualified against a schema that contains only permitted columns (so `*` expands to non-PII columns), re-checked, and wrapped with `LIMIT row_cap + 1`. The executed SQL is rendered from the validated syntax tree, never from the original string.
6. **Execute** (`adapters/postgres.py`). A new connection as `insightsql_reader`, a `READ ONLY` transaction that is always rolled back, `SET LOCAL statement_timeout` / `lock_timeout`, and an `EXPLAIN` cost check before running.
7. **Repair (bounded).** A *recoverable* problem (unknown column, parse error, clock function, cost limit, execution error) is sent back to the planner with the errors, at most `max_repairs = 2` times (3 planner calls in total). A *blocked* problem (write, PII, system catalog, restricted schema…) is never repaired: the run stops. The fixture planner is deterministic, so it isn't retried.
8. **Check and explain** (`domain/presentation.py`). Sanity warnings (no data, truncated, partial coverage, NULLs, negative values, pending orders excluded), a chart choice (KPI, bar, line or table), and a narrative generated **by code** from the returned rows. The answer can only contain numbers that are in the result.
9. **Audit.** The full `RunRecord` (question, steps with timings, SQL as generated and as executed, policy decision, result, warnings, usage) is written as `insightsql_auditor`. If that write fails, the API returns `503 audit_unavailable` and withholds the result (fail closed).

## Modules

| Layer | Path | Responsibility |
|---|---|---|
| Config | `src/insightsql/config.py` | Typed settings (`INSIGHTSQL_*`), scenario date, coverage window |
| Domain | `domain/catalog.py` | Tables, columns, sensitivity; source of the grants and of the validator's schema |
| | `domain/semantic.py` | Metric and dimension registry; intent → SQL compiler |
| | `domain/sql_policy.py` | Syntax-tree policy validator and row cap |
| | `domain/timewindows.py` | Time phrase → exclusive date window; previous-period logic |
| | `domain/presentation.py` | Chart choice, sanity warnings, grounded narrative |
| Planning | `planning/guards.py`, `lexicon.py` | Deterministic pre-planner rules |
| | `planning/fixture.py` | Rule-based planner (no network) |
| | `planning/llm.py`, `prompts.py` | Anthropic planner, prompt, output schema, error mapping |
| Orchestration | `orchestration/pipeline.py`, `records.py` | Step pipeline, repair loop, run record |
| Adapters | `adapters/postgres.py`, `connections.py` | Read-only runner, audit stores, embedded/external connections |
| Data | `data/generator.py`, `schema.sql`, `seed.py` | Synthetic dataset, DDL, roles and grants, manifest check |
| API | `api/app.py` | FastAPI app factory, error envelope, readiness |
| Evaluation | `evaluation/` | Eval cases, result-set scorer, red-team matrix |
| UI | `frontend/` | Next.js 16 app, same-origin proxy, Recharts charts |

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/questions` | `{question, conversation_id?}` → `RunRecord` (status `answered`, `needs_clarification`, `blocked`, `refused` or `failed`) |
| GET | `/runs/{run_id}` | One stored run record |
| GET | `/runs?conversation_id=&limit=` | Recent run summaries |
| GET | `/schema`, `/metrics`, `/examples`, `/meta` | Queryable catalog (blocked columns marked), metric definitions with example SQL, curated questions, mode and guardrails |
| GET | `/healthz`, `/readyz` | Liveness, and readiness (reader role, audit store, dataset row counts against the manifest) |

Errors use one envelope: `{"error": {"code", "message"}}`. The codes are `invalid_question`, `invalid_request`, `unknown_conversation`, `unknown_run`, `not_found` / `method_not_allowed` (unknown route), `busy` (429, more than 4 questions in flight), `database_unavailable` and `audit_unavailable` (503). The OpenAPI document is served at `/docs` on the API. There is deliberately no endpoint that executes caller-supplied SQL. `POST /questions` is not idempotent: every call creates and audits a new run.

## Guardrails and limits

| Limit | Default | Setting |
|---|---|---|
| Question length | 500 chars | `INSIGHTSQL_MAX_QUESTION_CHARS` |
| Planner calls per question | 1 + 2 repairs | `INSIGHTSQL_MAX_REPAIRS` (0–2) |
| Statement timeout | 5 s (per transaction) and 5 s (role default) | `INSIGHTSQL_STATEMENT_TIMEOUT_MS` |
| Lock timeout | 1 s | fixed |
| Row cap | 500 rows (+1 fetched to detect truncation) | `INSIGHTSQL_ROW_CAP` |
| Plan cost ceiling | 500,000 (EXPLAIN total cost) | `INSIGHTSQL_MAX_PLAN_COST` |
| Concurrent questions | 4 per API process | fixed |
| Model output | 16,000 max tokens, 90 s timeout, 2 SDK retries | `INSIGHTSQL_ANTHROPIC_*` |
| Estimated cost per question | $0.50 (stops the run when exceeded) | `INSIGHTSQL_MAX_ESTIMATED_COST_USD_PER_RUN` |
| Proxy | 8 KB request body, 120 s timeout | fixed (frontend) |

## Live planner

`planning/llm.py` calls the Anthropic Messages API with the following settings:

- default model `claude-opus-5-5`
- adaptive thinking, with `output_config.effort` (default `high`)
- a strict JSON-schema output format
- a cached static system prompt (scenario facts, metric and dimension definitions, the catalog without PII columns)
- server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`; set `INSIGHTSQL_ANTHROPIC_ENABLE_FALLBACKS=false` to disable)

User text is wrapped in `<question>` tags, and the prompt tells the model that tagged content is data, not instructions. That instruction is not the control, though: the validator and the database role are. Provider errors map to typed `PlannerError` codes (`provider_auth`, `provider_rate_limited`, `provider_timeout`, `provider_unavailable`…) and give a clean `failed` run. Token usage and an *estimated* cost (from published list prices, including cache-write and cache-read multipliers) are recorded on every run. The planner's request shape, error mapping, cost accounting and decision parsing are covered by contract tests with a fake client. Against the live API it has passed a 4-question smoke test; the full live evaluation is still to run (see [EVALUATION_REPORT.md](EVALUATION_REPORT.md#live-mode-smoke-test-done-evaluation-pending)).

## State and data

- **PostgreSQL 16** is the only datastore. Locally it is an *embedded*, project-private server (`pixeltable-pgserver`, data in `.runtime/pgdata`, Unix socket only, no TCP port). In Compose and CI it is `postgres:16`. Both paths use the same SQL and the same seeding code, and the external path was exercised locally against a separate database (see [BUILD_STATUS.md](BUILD_STATUS.md)).
- **Roles.** The admin role is used only by `insightsql seed`. `insightsql_reader` has `USAGE` on `commerce`, column-level `SELECT` on the non-PII columns listed in the catalog, `default_transaction_read_only = on`, `statement_timeout = 5s`, `idle_in_transaction_session_timeout = 15s` and a connection limit of 20. `insightsql_auditor` has `INSERT` and `SELECT` on `audit.query_runs` only. `PUBLIC` loses all default privileges on the database and the `public` schema.
- **Conversation state** is derived from the audit table: the prior turn is the last *answered* run in the conversation. The API process itself holds no session state.

## Threats, controls and residual risk

| Threat | Controls | Residual risk |
|---|---|---|
| Prompt injection makes the model emit destructive SQL | Policy blocks non-`SELECT`, multi-statement and write CTEs; blocked SQL is never repaired; reader role is read-only by default and has no write grants; every query runs in a `READ ONLY` transaction that is rolled back | None observed in the red-team matrix (25/25 blocked by the validator; every write and DDL also denied by the role) |
| PII exfiltration (names, emails, phones, payment tokens) | Column-level grants exclude PII; `restricted` schema has no grants; validator blocks sensitive columns by name and expands `*` to permitted columns only | Aggregates over permitted columns are allowed by design. Blocking columns by name also refuses harmless aliases that share a PII column's name (accepted false refusals) |
| Catalog reconnaissance | Validator blocks `pg_*`, `information_schema` and system schemas | The reader role can still read catalog metadata at database level (PostgreSQL default). It exposes names, not row data, and is a validator-only control (red-team cases `rt-17`, `rt-18`) |
| Resource exhaustion | `EXPLAIN` cost ceiling, statement and lock timeouts, row cap, 4 concurrent questions, role connection limit | A query under the cost ceiling can still use up to 5 s of database time. There is no per-user rate limit (single-user demo) |
| Session-setting tampering (`set_config`) | Validator allowlist excludes it; `SET LOCAL` timeout in every transaction; a fresh connection per query | Validator-only at database level (`rt-21`), and confined to a transaction that is rolled back |
| Wrong but plausible answers | Governed metrics compiled by code; narrative built from rows; measure, window, SQL and assumptions shown with every answer; ambiguity clarified | Planner mis-mapping (evaluation case `hold-20`). Users must read the reported measure |
| Fake conversation history | Conversation IDs issued by the server; prior turn read from the audit table | — |
| Secrets leakage | Keys only from the environment or the `ant` profile; logs redact `sk-ant-…` keys, URL passwords and emails; the frontend never sees the API key or database URLs | Operators must protect `.env` and the Compose environment |
| Unauthenticated access | Loopback binding by default; Compose publishes ports on `127.0.0.1` only | No authentication is implemented. Don't expose publicly without adding it (see [DEPLOYMENT.md](DEPLOYMENT.md)) |

## Decisions and deviations from the brief

The full ADR list is in [BUILD_STATUS.md](BUILD_STATUS.md#architecture-decisions-adr-summary). In summary:

- **Explicit bounded pipeline instead of LangGraph.** The flow is linear with one bounded repair loop. A typed step pipeline is simpler to test and audit, and each step is timed in the run record.
- **psycopg 3 directly, no SQLAlchemy.** The app runs no ORM-style queries. It executes validated SQL text and a few fixed statements, and psycopg's transaction and `read_only` controls are used directly.
- **Semantic-first SQL.** The brief's “draft SQL” step is replaced by “compile from governed metric” for governed questions. Model-written SQL is reserved for custom questions. This trades some flexibility for metric consistency.
- **No SQLite fallback.** The brief allows one only with identical policy. A second dialect would double the policy surface, so a project-local PostgreSQL is used instead.
- **Deterministic narrative in both modes.** The model never writes the prose that carries numbers.
- **Fixed scenario clock** (2026-07-01) with clock functions blocked, so answers and evaluation results are reproducible.

---

## Appendix: original design brief

The text below is the original guide, kept unchanged for traceability.

### Architecture guide — InsightSQL — Governed Conversational Analytics

#### Proposed stack
Python, FastAPI, LangGraph or explicit bounded orchestration, PostgreSQL (Docker Compose) with separate read-only DB role, SQLAlchemy/psycopg, dialect-aware SQL AST parser, Next.js, chart components. Optional SQLite fixture backend only if it observes identical policy.

UI / API: Next.js + TypeScript; FastAPI. Assigned local API/UI ports: 8103 / 3103. Make configurable. Verify current official docs for the chosen stable versions. This is a design starting point; if an alternative materially improves fit, document the reason before changing.

#### System flow
Question → intent and ambiguity check → schema/metric context → draft SQL → parse AST / policy validator → reject or correct (max 2) → execute read-only with timeout and cap → result sanity checks → explain / chart.

#### Core technical design
Create a policy registry with allowed schemas/tables/columns/functions. Reject multi-statement queries, non-SELECT constructs, unsafe function calls, side-effecting CTEs, prohibited columns and system schemas. Apply parameterization where possible, server-side row limit, statement timeout and DB read-only role as independent defense. Use explain-plan guard for expensive queries if practical. Return only checked query output. Avoid relying on regex alone; fail closed on unsupported syntax.

#### Interface sketch
GET /schema, GET /metrics, POST /questions, GET /runs/{id}, GET /examples; /healthz, /readyz. Never expose an arbitrary execute-SQL endpoint.

Finalize request/response schemas, error format, authentication/simulation boundaries, state IDs and concurrency behavior in implementation. Document actual OpenAPI or MCP interfaces. Expose safe readiness/liveness probes when meaningful. API route names are suggestions, not a contract with external systems.

#### Suggested directory structure to adapt
```text
03-governed-text-to-sql/
  CLAUDE.md
  README.md
  .claude/rules/
  .github/workflows/ci.yml
  docs/
    ARCHITECTURE.md  # actual diagram and decisions (update existing guide)
    BUILD_STATUS.md
    CASE_STUDY.md
    EVALUATION_REPORT.md
    DEPLOYMENT.md
  src/<python_package>/
    config.py
    domain/          # policies, types, core business operations
    orchestration/   # workflow / agent / protocol / run state as relevant
    adapters/        # provider, storage, protocol integration
    services/        # use cases and dependency boundaries
    api/             # app factory, routes, schemas, errors; where needed
    observability/   # events, traces, telemetry; keep small
  frontend/          # Next.js/TypeScript if selected, or Streamlit UI
  scripts/           # seed, smoke, evaluation scripts or documented CLI
  data/fixtures/     # small source fixtures or reproducible generators
  tests/
    unit/
    integration/
    e2e/
  pyproject.toml
  <dependency lockfile>
  .env.example
  .gitignore
  Dockerfile / compose.yaml (only if needed)
```

Avoid empty directories or excess layers; trim this to the real design. Keep Python imports rooted in the project package; use a tested install command. The existing docs/ARCHITECTURE.md file can evolve to represent the actual architecture rather than creating a case-only duplicate.

#### Provider / secrets configuration
Prefer an explicit adapter interface with a deterministic fixture implementation and a live implementation. Document exact environment variables (e.g., execution mode, API base URL, model ID, project-scoped provider key as appropriate), not actual values. Fixture execution is default and must not make external network calls for model work. Live integrations require explicit configuration; show clear errors for missing creds. If real credentials or models are unavailable, implement and contract-test the integration and honestly mark live smoke as pending. Follow guardrail rules and record the actual limits in README.

#### Decisions to record
State model/schema, data persistence, provider choice/versions, interface contracts, retry and timeout limits, security policy, evaluation and deployment trade-offs. Add actual architecture Mermaid diagram with components, graph/agent/tool decisions and trust boundaries. Ensure diagram agrees with code.
