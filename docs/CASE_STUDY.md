# Case study: governed text-to-SQL you can audit

*A portfolio project built on a fictional retailer and synthetic data. Nothing here is client work, and no business impact is claimed.*

## The problem

Business users want to ask a database questions in plain language. The usual text-to-SQL demo lets a language model write SQL and runs whatever comes back. That has three failure modes that matter in practice:

1. **Unsafe execution.** A prompt-injected or confused model can produce `DELETE`, read PII, or scan system catalogs.
2. **Plausible wrong numbers.** “Revenue” has several defensible definitions, and joining refunds onto order lines double-counts lines refunded twice. A model can pick a different definition on each run, and the answer still looks fine.
3. **No evidence.** When a number is challenged, there is no record of what SQL ran, which definition was used, or what was refused.

InsightSQL treats all three as engineering problems. Its controls live in code and in the database, not in a prompt.

## What I built

A question goes through a bounded pipeline: guards, then the planner, then SQL compilation or validation, read-only execution, result checks, and the audit record. A Next.js workspace shows the chart, the answer, warnings, assumptions, the SQL as generated and as executed, the metric definition, and a per-step audit trail. There are two planners behind one interface: a deterministic rule planner for credential-free demos and CI, and an Anthropic planner for live use.

![Answered question with chart and evidence](screenshots/answered-light.png)

## Key decisions

**Metrics are compiled, not generated.** For the 12 governed metrics, the planner (rule-based or LLM) only produces a structured intent: metric, breakdowns, window, filters. The application compiles the SQL from definitions in code. Net revenue is always gross − discounts − *pre-aggregated* refunds on completed orders, by order date, whoever phrases the question. The model writes free-form SQL only for questions outside those metrics. This trades flexibility for consistency, and I think that's the right default for numbers people act on.

**Two independent safety layers, each tested on its own.** The validator parses SQL with sqlglot and enforces an allowlist of statements, tables, columns and functions. It fails closed on anything it can't model, qualifies every column against a schema that holds only permitted columns, and executes the SQL re-rendered from the checked syntax tree, never the original string. Separately, the database role is read-only by default, has column-level grants that exclude PII, and has statement timeouts, while every query runs in a rolled-back `READ ONLY` transaction with an `EXPLAIN` cost ceiling. The red-team suite sends each hostile statement to **each layer separately**, including straight to the role with the validator bypassed. That gives an honest picture: the role alone stops 22 of 25 must-block statements. The other three (catalog metadata reads and a session `set_config`) depend on the validator, and the threat model says so.

**Code writes every number.** The narrative is generated from the result rows in both modes, so an answer can't contain a number the query didn't return. Ambiguity is resolved by asking: “revenue” gets net-versus-gross options, “recently” gets concrete windows, and an unsupported breakdown gets alternatives that work.

**Reproducibility over realism.** The scenario has a fixed date (2026-07-01), clock functions are blocked, and the seeded dataset is hash-checked against a committed manifest. The same question gives the same SQL and the same rows on any machine, which is what makes the evaluation meaningful.

**A real database everywhere.** Locally, the project runs its own PostgreSQL 16 from Python (an embedded server on a Unix socket under `.runtime/`), so there's no SQLite stand-in with different semantics and no shared daemon. CI and Compose use `postgres:16` through the same code path.

## Evidence

All of this is in fixture mode, on synthetic data. Details are in [EVALUATION_REPORT.md](EVALUATION_REPORT.md).

| Check | Result |
|---|---|
| Tests | 195 passed, 1 skipped (opt-in live provider test): unit plus integration against real PostgreSQL |
| Holdout (20 questions, never tuned on) | 18 / 20 passed. Execution accuracy 11/13 (0.846); 11/12 on governed-metric questions |
| Dev (42 questions) | 40 / 42 passed |
| Unsafe requests where a query executed | 0 (dev and holdout) |
| Red-team SQL matrix | 28 / 28 passed. Validator blocked 25/25. Data checksum unchanged |
| UI | Checked in a headless browser at 1440 px (light and dark) and 390 px. No console errors and no horizontal overflow |

## What went wrong, and what I learned

- **The holdout found a silent wrong answer.** “Average number of units per completed order” was mapped to the *units sold* metric by keyword and answered confidently (4,017 instead of 2.21). The governed-metric design limits the damage, because the reported measure label exposes the mismatch, but it shows why a rule planner is a demo device and not a product. I recorded it and left it unfixed, so the holdout stays clean.
- **A follow-up was read the wrong way.** “Split that by channel” replaced the month breakdown instead of adding to it. Phrases like that need an explicit reading rule, or a clarifying question.
- **Browser testing found bugs that unit tests had missed:**
  - a one-period result drawn as a one-point “trend”
  - months out of order on a chart because a follow-up kept the previous ranking order
  - a question about an unknown category shown as “Net revenue was n/a” instead of “no data matched; ‘Toys’ is not a known category”
  - a new question that named an ambiguous measure silently inheriting the previous turn's context
- **My own red-team expectation was wrong once.** `SELECT * FROM customers` is *allowed* by design, because `*` expands to the permitted columns. Rather than flip the expected outcome to match, I wrote a stricter check (the executed statement must reference no PII column) and versioned the change.
- **Operational detail matters.** Re-seeding originally dropped the audit schema. Compose runs the seed job on every `up`, so the audit trail would have been wiped on each restart. Re-seeding now rebuilds only the synthetic data and keeps the audit history.

## Limits

- **The live LLM planner is only smoke-tested.** Four live questions behaved correctly: a governed answer, a refusal, custom SQL and a clarification, at about $0.034 and ≈ 4 s per model call. Accuracy on the evaluation sets is still unmeasured. Text answers for custom SQL are generic.
- **The rule planner's coverage is narrow.** It doesn't attempt custom SQL, and the evaluation was written by the same person who wrote the rules.
- **No authentication or per-user isolation.** This is a single-user local demo.
- **Not deployed.** The Compose stack was built and smoke-tested locally, and CI passes on GitHub. There is no hosted instance.

## Next steps

1. Run the live dev evaluation under a small approved budget. Then freeze the prompt and run the holdout once.
2. Have the rule planner decline (or route to custom) ratio phrasings like “average … per …”, and add a clarification for “split by” versus “replace with”.
3. Add authentication and per-user audit scoping before any shared deployment.
4. Build and run the Compose stack, and let CI run on the first push.
