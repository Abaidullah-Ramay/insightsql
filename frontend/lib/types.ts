// Types mirroring the FastAPI contract (src/insightsql/orchestration/records.py and api/app.py).

export type RunStatus = "answered" | "needs_clarification" | "blocked" | "refused" | "failed";
export type Unit = "usd" | "count" | "percent";

export interface ClarificationOption {
  label: string;
  resolved_question: string;
}

export interface Step {
  name: string;
  status: "ok" | "blocked" | "failed" | "retry" | "skipped";
  detail: string;
  duration_ms: number;
}

export interface PolicyIssue {
  code: string;
  message: string;
  recoverable: boolean;
}

export interface ChartSpec {
  type: "kpi" | "bar" | "line" | "table";
  y: string | null;
  x: string | null;
  series: string | null;
  unit: Unit | null;
  y_label: string | null;
  x_label: string | null;
}

export type Cell = string | number | boolean | null;

export interface RunRecord {
  run_id: string;
  conversation_id: string;
  created_at: string;
  question: string;
  mode: "fixture" | "live";
  planner: { name: string; model: string | null; simulated: boolean };
  dataset_version: string;
  status: RunStatus;
  answer: string | null;
  intent: { metric: string; dimensions: string[]; sort: string | null; limit: number | null } | null;
  metric: { key: string; label: string; unit: Unit; definition: string } | null;
  time_window: { label: string; display: string; start: string; end_exclusive: string } | null;
  sql: { source: "compiled" | "model" | "fixture_passthrough"; generated: string; executed: string | null } | null;
  policy: { allowed: boolean; issues: PolicyIssue[]; tables: string[]; enforced_by: "validator" | "database" | "none" } | null;
  result: {
    columns: { name: string; type: string }[];
    rows: Cell[][];
    row_count: number;
    truncated: boolean;
    elapsed_ms: number;
    plan_cost: number;
  } | null;
  chart: ChartSpec | null;
  warnings: { code: string; message: string }[];
  clarification: { question: string; options: ClarificationOption[] } | null;
  refusal: { code: string; reason: string } | null;
  error: { code: string; message: string } | null;
  assumptions: string[];
  steps: Step[];
  usage: { planner_calls: number; input_tokens: number; output_tokens: number; estimated_cost_usd: number };
  latency_ms: number;
}

export interface Meta {
  mode: "fixture" | "live";
  planner: { name: string; model: string | null; simulated: boolean };
  dataset_version: string;
  scenario_reference_date: string;
  coverage: { start: string; end_exclusive: string };
  guardrails: { row_cap: number; statement_timeout_ms: number; max_repairs: number; max_question_chars: number };
}

export interface MetricDef {
  key: string;
  label: string;
  unit: Unit;
  definition: string;
  dimensions: string[];
  example_sql: string;
  example_window: string | null;
}

export interface TableDef {
  table: string;
  description: string;
  queryable: boolean;
  columns: { name: string; type: string; description: string; sensitivity: "public" | "blocked" }[];
}

export interface Example {
  group: string;
  question: string;
}

export interface RunSummary {
  run_id: string;
  conversation_id: string;
  created_at: string;
  question: string;
  status: RunStatus;
  mode: string;
  latency_ms: number | null;
  sql_source: string | null;
}

export interface ApiErrorBody {
  error: { code: string; message: string };
}
