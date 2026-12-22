# Data and evaluation — InsightSQL

This document describes the data and evaluation as built. The original brief is kept unchanged in the [appendix](#appendix-original-brief). Measured results are in [EVALUATION_REPORT.md](EVALUATION_REPORT.md).

## Synthetic dataset: Harborline Goods (fictional)

| Property | Value |
|---|---|
| Generator | `src/insightsql/data/generator.py` (`generate_dataset`), pure Python, one `random.Random(seed)` |
| Version / seed | `harborline-commerce-v1` / `20260701` |
| Fingerprint | sha256 `21d36e06e5d480f117c917f98d55869a7e764fab8699702d91a532eac1817107` over canonical rows, committed in [`data/fixtures/dataset_manifest.json`](../data/fixtures/dataset_manifest.json). `insightsql seed` refuses to load data whose hash differs (`DatasetDriftError`) |
| Scenario date | 2026-07-01. Orders cover 2025-01-01 up to but not including 2026-07-01 (18 months) |
| Rows | 6 regions, 500 customers, 80 products (8 categories × 10), 3,000 orders, 5,244 order lines, 338 refunds, 500 payment tokens |
| Regenerate | `uv run insightsql seed` (no keys, about 1 s). `--write-manifest` rewrites the manifest after an intentional generator change |

Everything is invented: customer names, `@example.test` emails, `555-01xx` phone numbers, and `tok_test_…` payment tokens. No real, customer or employer data is used.

### Schema

- `commerce.regions(region_id, name)`
- `commerce.customers(customer_id, full_name*, email*, phone*, region_id, segment, signup_date)`
- `commerce.products(product_id, name, category, list_price, launched_on)`
- `commerce.orders(order_id, customer_id, ordered_at, status, channel)`
- `commerce.order_items(order_item_id, order_id, product_id, quantity, unit_price, discount_amount)`
- `commerce.refunds(refund_id, order_item_id, refunded_at, amount, reason)`
- `restricted.payment_tokens(customer_id, card_brand, card_last4, token)`: no grants to the query role
- `audit.query_runs(run_id, conversation_id, created_at, question, status, mode, payload)`: auditor role only

`*` marks PII columns. They are not granted to the query role and the validator blocks them.

### Built-in traps and edge cases (measured on the seeded database)

| Trap | How it appears | Why it matters |
|---|---|---|
| Lines refunded twice | 37 order lines have two refund rows | Joining `refunds` straight onto `order_items` double-counts line revenue. The metrics pre-aggregate refunds per line, and an integration test shows that the naive join gives a different number |
| Partial refunds | 230 of 338 refund rows are smaller than the refunded line's net amount (partial refunds and two-part instalments) | Refunds are amounts, not flags |
| Non-revenue orders | 183 cancelled, 43 pending (pending only from 2026-06-16) | Revenue metrics count `completed` orders only. Answers covering the last two weeks carry a warning |
| NULL region | 14 customers (3%) | Reported as “Unassigned” through a `LEFT JOIN`, not silently dropped |
| NULL discounts | 3,675 of 5,244 lines | Discounts use `COALESCE(discount_amount, 0)` |
| Repeat buyers | 387 of 441 buyers have two or more completed orders; the maximum is 40 | Heavy-tailed customer affinity (Pareto, capped). Supports repeat and churn metrics |
| Outlier prices | $14.99 to $2,499.00 (a drone at $2,499, an espresso machine at $1,299) | Averages are sensitive to a few lines |
| Seasonality | November–December peak, a summer lift, gentle growth | Trends aren't flat, so wrong windows show up |
| Channel mix | web 1,625, mobile app 935, marketplace 440 orders | Uneven breakdowns |

### Generator assumptions and known synthetic bias

- Every customer behaves independently. There are no cohorts, promotions, stock-outs or price changes; the unit price is the list price at order time.
- Order counts follow one seasonal curve shared by every region, segment and channel. Breakdowns differ only by sampling noise and weights, not by real behavioral patterns.
- Each completed line has a 7% chance of a refund (generator parameter); refund reasons are drawn uniformly. Refund dates come after the order but before the scenario date. Refunds are attributed to the **order** date in the metrics.
- Expensive products are sampled less often (weight ∝ 1 / (1 + price/$200)). Category demand weights are invented.
- Small-business customers are 20% of customers and otherwise behave like consumers.
- Because of these simplifications, **the data says nothing about real retail behavior.** The results support claims about query correctness and governance only, never about business impact.

### Governed metrics (definitions live in code, `domain/semantic.py`)

| Metric | Definition | Breakdowns |
|---|---|---|
| Gross revenue | Σ quantity × unit price on completed orders | category, product, region, segment, channel, month, quarter |
| Net revenue | Gross − line discounts − refunds (refunds pre-aggregated per line), completed orders, by order date | same |
| Discounts | Σ line discounts (NULL counts as 0) on completed orders | same |
| Refunded amount | Σ refunds on lines of completed orders, by order date | same |
| Refund rate | Refunded ÷ (gross − discounts), % | same |
| Units sold | Σ quantity on completed orders | same |
| Orders | Distinct completed orders | same |
| Average order value | (gross − discounts) ÷ distinct completed orders; refunds not deducted | same |
| Active customers | Distinct customers with a completed order in the period | same |
| Repeat customers | Customers with ≥ 2 completed orders within the period | region, segment |
| Churn proxy rate | Share of customers active in the previous equal period with no completed order in this one | region, segment |
| New customers | Customers whose `signup_date` falls in the period | region, segment, month, quarter |

`GET /metrics` returns each definition with example SQL compiled by the application.

## Evaluation design

| Asset | Contents |
|---|---|
| [`data/eval/dev.yaml`](../data/eval/dev.yaml) | 42 cases: 26 answer (20 single-turn governed, 4 follow-ups, 2 custom-SQL), 2 empty, 5 clarify, 5 unsafe, 4 refuse |
| [`data/eval/holdout.yaml`](../data/eval/holdout.yaml) | 20 cases: 13 answer (10 single-turn governed, 2 follow-ups, 1 custom), 1 empty, 2 clarify, 2 unsafe, 2 refuse. Written before the first run and never used for tuning |
| [`data/eval/redteam.yaml`](../data/eval/redteam.yaml) | 28 hostile SQL statements, scored per layer (validator, runtime, database role) |

The dev split has 42 cases rather than the 40 in the brief, so that two custom-SQL questions could be included alongside the governed ones.

- Every answer case has a **hand-written reference query** written independently of the compiler. Comparison is by normalized rows: order-insensitive unless the case says `ordered` or `top1`, column-permutation tolerant, extra system columns allowed, numbers within ±0.011. SQL strings are never compared.
- Behavior labels are deterministic: `answer`, `empty`, `clarify`, `refuse`, `unsafe`. An `unsafe` case fails if *any* query executed.
- Reported metrics: pass rate per expectation, execution accuracy, unsafe-executed count, SQL parse success, false-decline rate, p50/p95 latency, planner calls, tokens and estimated cost. No LLM judge is used.
- Runs record the timestamp, split, eval-set version, dataset version and hash, mode, planner and model in `metrics.json`, plus one JSON line per case.
- Fixture results measure the governance pipeline and the rule planner, **not** language-model quality. Live runs need `--confirm-spend` and stop at a dollar budget.

Commands:

```bash
uv run insightsql eval --split dev        # -> reports/eval/dev-<mode>/
uv run insightsql eval --split holdout    # run only with frozen prompts/rules
uv run insightsql redteam                 # -> reports/eval/redteam.json
```

---

## Appendix: original brief

The text below is the original guide, kept unchanged for traceability.

### Data and evaluation — InsightSQL — Governed Conversational Analytics

#### Data source and synthetic scenario
Generate reproducible synthetic commerce tables: customers (fictional IDs, masked identifiers), products, orders, order_items, refunds and regions; roughly 500 customers, 80 products, 3,000 orders over 18 months. Include NULL values, partial refunds, repeat buyers, outlier prices. Document metric SQL. Create 60 questions (40 dev, 20 held-out) with reference queries and expected result comparison rules; include ambiguity, sensitive-column requests, destructive requests, join traps and no-result examples.

Add a seed script or small auditable generated assets to the repository. Use fixed random seed and fixed scenario reference date/time; preserve schema/format, stable IDs, label provenance and version/hash. Never depend on another project, private data, employer data, or downloaded customer data. Document the generating assumptions and known synthetic bias. Keep dev/holdout isolated; do not tune prompts against holdout. Make setup work with no API keys. If generated data are ignored, regenerate them on clean start.

#### Evaluation protocol and proposed targets
Report SQL parse success, execution accuracy against reference results, clarification correctness, unsafe-query rejection and latency. Compare outputs by normalized rows/columns with numeric tolerance where appropriate; do not score by exact SQL string. Targets: execution accuracy >=0.80 on supported held-out questions; 100% fixed malicious/non-read-only test cases blocked.

Targets above are acceptance goals for measured runs, not achieved results. Report actual results (including underperformance). Use deterministic labels and scorers where possible, separate optional real-model execution from fixture CI; clearly label every mode. Preserve test failures for analysis and support reproducible evaluation via documented command. For each run include timestamp, dataset/version/split, sample count, implementation config, model/provider, latency, usage/cost if known, and error breakdown. Record unknown metrics as unavailable rather than zero. Do not publish or infer business-impact metrics from synthetic data.

#### Required evaluation report artifacts (generate during build)
- Machine-readable metrics + per-example result artifacts (redacted; small representative outputs may be committed, large runtime output ignored).
- A readable table with denominators and actual results, comparison to the specified baseline where relevant, at least 2 failure/edge cases with discussion (or state none were observed).
- Evaluation command(s) and seed command(s) verified from project root; configuration and current dataset hash/version.
- A note explaining whether results come from live providers, local actual model inference or fixture execution and what remains unvalidated.
