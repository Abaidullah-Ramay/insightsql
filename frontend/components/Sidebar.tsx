"use client";

import { useState } from "react";

import { StatusBadge } from "@/components/RunCard";
import { humanize, shortId, UNIT_LABEL } from "@/lib/format";
import type { Example, MetricDef, RunSummary, TableDef } from "@/lib/types";

type Tab = "examples" | "metrics" | "schema" | "audit";
const TABS: { key: Tab; label: string }[] = [
  { key: "examples", label: "Examples" },
  { key: "metrics", label: "Metrics" },
  { key: "schema", label: "Schema" },
  { key: "audit", label: "Audit log" },
];

interface Props {
  examples: Example[];
  metrics: MetricDef[];
  tables: TableDef[];
  runs: RunSummary[] | null;
  busy: boolean;
  onAsk: (question: string, fresh: boolean) => void;
  onRefreshRuns: () => void;
}

export function Sidebar({ examples, metrics, tables, runs, busy, onAsk, onRefreshRuns }: Props) {
  const [tab, setTab] = useState<Tab>("examples");
  const groups = [...new Set(examples.map((e) => e.group))];

  return (
    <aside className="sidebar" aria-label="Reference panel">
      <div className="tabs" role="tablist" aria-label="Reference sections">
        {TABS.map((t) => (
          <button key={t.key} type="button" role="tab" id={`tab-${t.key}`} aria-selected={tab === t.key}
            aria-controls={`panel-${t.key}`} className={tab === t.key ? "tab active" : "tab"}
            onClick={() => {
              setTab(t.key);
              if (t.key === "audit") onRefreshRuns();
            }}>
            {t.label}
          </button>
        ))}
      </div>

      <div className="panel" role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`}>
        {tab === "examples" &&
          groups.map((g) => (
            <section key={g}>
              <h3 className="panel-h">{g}</h3>
              <ul className="example-list">
                {examples.filter((e) => e.group === g).map((e) => (
                  <li key={e.question}>
                    <button type="button" className="example" disabled={busy} onClick={() => onAsk(e.question, true)}>
                      {e.question}
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          ))}

        {tab === "metrics" && (
          <>
            <p className="muted small">
              Governed metrics are compiled to SQL by the application, never written by the model.
            </p>
            {metrics.map((m) => (
              <details key={m.key} className="metric">
                <summary>
                  <span>{m.label}</span> <span className="muted small">{UNIT_LABEL[m.unit]}</span>
                </summary>
                <p>{m.definition}</p>
                <p className="muted small">Breakdowns: {m.dimensions.map(humanize).join(", ")}</p>
                <pre className="sql small" tabIndex={0}><code>{m.example_sql}</code></pre>
              </details>
            ))}
          </>
        )}

        {tab === "schema" && (
          <>
            <p className="muted small">Columns marked <span className="tag tag-blocked">blocked</span> are not granted to the query role.</p>
            {tables.map((t) => (
              <details key={t.table} className="metric">
                <summary>
                  <span className="mono">{t.table}</span>
                  {!t.queryable && <span className="tag tag-blocked">restricted</span>}
                </summary>
                <p className="small">{t.description}</p>
                <ul className="columns">
                  {t.columns.map((c) => (
                    <li key={c.name}>
                      <span className="mono">{c.name}</span> <span className="muted small">{c.type}</span>
                      {c.sensitivity === "blocked" && <span className="tag tag-blocked">blocked</span>}
                    </li>
                  ))}
                </ul>
              </details>
            ))}
          </>
        )}

        {tab === "audit" && (
          <>
            <p className="muted small">Every run is persisted with its SQL, policy decision and steps.</p>
            {runs === null && <p className="muted">Loading audit log…</p>}
            {runs?.length === 0 && <p className="muted">No runs recorded yet.</p>}
            <ul className="audit-list">
              {runs?.map((r) => (
                <li key={r.run_id}>
                  <a href={`/api/runs/${r.run_id}`} target="_blank" rel="noreferrer">{r.question}</a>
                  <div className="audit-meta">
                    <StatusBadge status={r.status} />
                    <span className="muted small mono">{shortId(r.run_id)}</span>
                    <time className="muted small" dateTime={r.created_at}>
                      {new Date(r.created_at).toLocaleString()}
                    </time>
                  </div>
                </li>
              ))}
            </ul>
          </>
        )}
      </div>
    </aside>
  );
}
