"use client";

import { ResultChart } from "@/components/ResultChart";
import { formatValue, humanize, shortId, UNIT_LABEL } from "@/lib/format";
import type { RunRecord, RunStatus } from "@/lib/types";

const STATUS: Record<RunStatus, { label: string; tone: string; icon: string }> = {
  answered: { label: "Answered", tone: "good", icon: "✓" },
  needs_clarification: { label: "Needs clarification", tone: "info", icon: "?" },
  blocked: { label: "Blocked by policy", tone: "critical", icon: "⛔" },
  refused: { label: "Out of scope", tone: "warning", icon: "!" },
  failed: { label: "Failed", tone: "critical", icon: "×" },
};

const SQL_SOURCE: Record<string, string> = {
  compiled: "Compiled from governed metric definition",
  model: "Written by the language model (custom question)",
  fixture_passthrough: "Fixture planner adversarial pass-through (simulated model output)",
};

export function StatusBadge({ status }: { status: RunStatus }) {
  const s = STATUS[status];
  return (
    <span className={`badge badge-${s.tone}`}>
      <span aria-hidden="true">{s.icon}</span> {s.label}
    </span>
  );
}

function DataTable({ record }: { record: RunRecord }) {
  const result = record.result;
  if (!result) return null;
  const unitFor = (col: string) => (record.metric && col === record.metric.key ? record.metric.unit : null);
  return (
    <div className="table-wrap" tabIndex={0} aria-label="Result rows">
      <table>
        <caption className="sr-only">Query result, {result.row_count} rows</caption>
        <thead>
          <tr>
            {result.columns.map((c) => (
              <th key={c.name} scope="col" className={c.type === "number" ? "num" : undefined}>
                {humanize(c.name)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {result.rows.map((row, i) => (
            <tr key={i}>
              {row.map((cell, j) => {
                const col = result.columns[j];
                return (
                  <td key={j} className={col?.type === "number" ? "num" : undefined}>
                    {col?.type === "number" ? formatValue(cell, unitFor(col.name)) : String(cell ?? "∅")}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Evidence({ record }: { record: RunRecord }) {
  const r = record.result;
  const items: [string, string][] = [];
  if (record.metric) items.push(["Measure", `${record.metric.label} (${UNIT_LABEL[record.metric.unit]})`]);
  if (record.time_window) items.push(["Date window", `${record.time_window.label} · ${record.time_window.display}`]);
  if (r) {
    items.push(["Rows", `${r.row_count}${r.truncated ? " (truncated at row cap)" : ""}`]);
    items.push(["Query time", `${r.elapsed_ms} ms`]);
  }
  if (record.policy?.tables.length) items.push(["Tables read", record.policy.tables.join(", ")]);
  items.push(["Total latency", `${record.latency_ms} ms`]);
  return (
    <dl className="evidence">
      {items.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

export function RunCard({ record, onAsk, busy }: { record: RunRecord; onAsk: (q: string) => void; busy: boolean }) {
  const blocked = record.status === "blocked";
  return (
    <article className={`card run run-${record.status}`} aria-labelledby={`q-${record.run_id}`}>
      <header className="run-head">
        <h3 id={`q-${record.run_id}`} className="run-question">{record.question}</h3>
        <div className="run-meta">
          <StatusBadge status={record.status} />
          <a className="muted mono" href={`/api/runs/${record.run_id}`} target="_blank" rel="noreferrer"
            title="Open the stored audit record (JSON)">
            run {shortId(record.run_id)}
          </a>
        </div>
      </header>

      {record.answer && <p className={`answer ${blocked ? "answer-blocked" : ""}`}>{record.answer}</p>}

      {record.clarification && (
        <div className="clarify" role="group" aria-label="Clarification options">
          {record.clarification.options.map((o) => (
            <button key={o.label} type="button" className="chip" disabled={busy} onClick={() => onAsk(o.resolved_question)}
              title={o.resolved_question}>
              {o.label}
            </button>
          ))}
        </div>
      )}

      {blocked && record.policy && (
        <section className="policy-block" aria-label="Policy decision">
          <h4>
            Enforced by {record.policy.enforced_by === "database" ? "the database role (defense in depth)" : "the SQL policy validator"}
          </h4>
          <ul>
            {record.policy.issues.map((i) => (
              <li key={i.code + i.message}>
                <code>{i.code}</code> {i.message}
              </li>
            ))}
          </ul>
        </section>
      )}

      {record.warnings.length > 0 && (
        <ul className="warnings" aria-label="Result warnings">
          {record.warnings.map((w) => (
            <li key={w.code}><span aria-hidden="true">⚠</span> {w.message}</li>
          ))}
        </ul>
      )}

      {record.status === "answered" && (
        <>
          <ResultChart record={record} />
          <Evidence record={record} />
        </>
      )}

      {record.assumptions.length > 0 && (
        <ul className="assumptions" aria-label="Assumptions">
          {record.assumptions.map((a) => <li key={a}>{a}</li>)}
        </ul>
      )}

      <div className="details-group">
        {record.result && record.result.row_count > 0 && (
          <details>
            <summary>Result table ({record.result.row_count} rows)</summary>
            <DataTable record={record} />
          </details>
        )}
        {record.sql && (
          <details open={blocked}>
            <summary>{blocked ? "Blocked SQL — not executed" : "SQL"}</summary>
            <p className="muted small">{SQL_SOURCE[record.sql.source]}</p>
            <pre className="sql" tabIndex={0}><code>{record.sql.generated}</code></pre>
            {record.sql.executed && (
              <details className="nested">
                <summary>Executed form (validated AST, qualified, row-capped)</summary>
                <pre className="sql" tabIndex={0}><code>{record.sql.executed}</code></pre>
              </details>
            )}
          </details>
        )}
        {record.metric && (
          <details>
            <summary>Metric definition: {record.metric.label}</summary>
            <p>{record.metric.definition}</p>
          </details>
        )}
        <details>
          <summary>Pipeline audit trail ({record.steps.length} step{record.steps.length === 1 ? "" : "s"})</summary>
          <ol className="steps">
            {record.steps.map((s) => (
              <li key={s.name} className={`step step-${s.status}`}>
                <span className="step-name">{humanize(s.name)}</span>
                <span className="step-status">{s.status}</span>
                <span className="step-time">{s.duration_ms} ms</span>
                {s.detail && <span className="step-detail">{s.detail}</span>}
              </li>
            ))}
          </ol>
          <p className="muted small">
            Planner: {record.planner.name}
            {record.planner.simulated ? " (simulated, no language model)" : ` · ${record.planner.model}`} · calls{" "}
            {record.usage.planner_calls}
            {!record.planner.simulated &&
              ` · ${record.usage.input_tokens} in / ${record.usage.output_tokens} out tokens · est. $${record.usage.estimated_cost_usd.toFixed(4)}`}
            {" "}· dataset {record.dataset_version}
          </p>
        </details>
      </div>
    </article>
  );
}
