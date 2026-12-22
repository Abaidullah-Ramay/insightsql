"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { RunCard } from "@/components/RunCard";
import { Sidebar } from "@/components/Sidebar";
import { api, ApiError } from "@/lib/api";
import type { Example, Meta, MetricDef, RunRecord, RunSummary, TableDef } from "@/lib/types";

type Readiness = "checking" | "ready" | "degraded";

export function Workspace() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [readiness, setReadiness] = useState<Readiness>("checking");
  const [loadError, setLoadError] = useState<string | null>(null);
  const [examples, setExamples] = useState<Example[]>([]);
  const [metrics, setMetrics] = useState<MetricDef[]>([]);
  const [tables, setTables] = useState<TableDef[]>([]);
  const [runs, setRuns] = useState<RunSummary[] | null>(null);

  const [thread, setThread] = useState<RunRecord[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [question, setQuestion] = useState("");
  const [pending, setPending] = useState<string | null>(null);
  const [askError, setAskError] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const [m, ex, mt, tb] = await Promise.all([api.meta(), api.examples(), api.metrics(), api.schema()]);
      setMeta(m);
      setExamples(ex);
      setMetrics(mt);
      setTables(tb);
    } catch (e) {
      setLoadError(e instanceof ApiError ? e.message : "Could not load the workspace.");
    }
    try {
      const r = await api.ready();
      setReadiness(r.ready ? "ready" : "degraded");
    } catch {
      setReadiness("degraded");
    }
  }, []);

  useEffect(() => {
    // Initial data fetch on mount; state updates happen after the awaited requests resolve.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [thread.length, pending]);

  const refreshRuns = useCallback(() => {
    setRuns(null);
    api.recentRuns().then(setRuns, () => setRuns([]));
  }, []);

  const ask = useCallback(
    async (text: string, fresh = false) => {
      const q = text.trim();
      if (!q || pending) return;
      const convo = fresh ? null : conversationId;
      if (fresh) setThread([]);
      setPending(q);
      setAskError(null);
      try {
        const record = await api.ask(q, convo);
        setConversationId(record.conversation_id);
        setThread((t) => [...(fresh ? [] : t), record]);
        setQuestion("");
      } catch (e) {
        setAskError(e instanceof ApiError ? `${e.message} (${e.code})` : "Unexpected error.");
      } finally {
        setPending(null);
      }
    },
    [conversationId, pending],
  );

  const newConversation = () => {
    setThread([]);
    setConversationId(null);
    setAskError(null);
    setQuestion("");
  };

  const maxChars = meta?.guardrails.max_question_chars ?? 500;
  const busy = pending !== null;
  const simulated = meta?.planner.simulated ?? true;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <h1>InsightSQL</h1>
          <span className="muted small">Governed conversational analytics · Harborline Goods (fictional)</span>
        </div>
        <div className="topbar-meta">
          {meta && (
            <span className={`mode ${simulated ? "mode-fixture" : "mode-live"}`}
              title={simulated ? "Questions are planned by deterministic rules. No language model is called." : `Planner model: ${meta.planner.model}`}>
              {simulated ? "Fixture mode · simulated planner (no LLM)" : `Live mode · ${meta.planner.model}`}
            </span>
          )}
          {meta && (
            <span className="muted small" title="All relative dates resolve against this fixed scenario date">
              Scenario date {meta.scenario_reference_date} · data {meta.coverage.start} → {meta.coverage.end_exclusive} (excl.)
            </span>
          )}
          <span className={`ready ready-${readiness}`} role="status">
            <span aria-hidden="true">●</span>{" "}
            {readiness === "checking" ? "Checking…" : readiness === "ready" ? "Database ready" : "Not ready"}
          </span>
        </div>
      </header>

      {loadError && (
        <div className="banner banner-error" role="alert">
          {loadError} Is the API running on port 8103?{" "}
          <button type="button" className="link" onClick={() => void load()}>Retry</button>
        </div>
      )}

      <div className="layout">
        <Sidebar examples={examples} metrics={metrics} tables={tables} runs={runs} busy={busy}
          onAsk={(q, fresh) => void ask(q, fresh)} onRefreshRuns={refreshRuns} />

        <main className="main" aria-label="Conversation">
          <div className="thread" aria-live="polite">
            {thread.length === 0 && !pending && (
              <div className="empty">
                <h2>Ask a business question about Harborline Goods</h2>
                <p className="muted">
                  Answers come from read-only SQL against a seeded PostgreSQL database. Every query is validated,
                  bounded and recorded. Try an example from the panel, or ask a follow-up such as
                  “break that down by region”.
                </p>
                {meta && (
                  <p className="muted small">
                    Guardrails: {meta.guardrails.row_cap} row cap · {meta.guardrails.statement_timeout_ms / 1000}s statement
                    timeout · {meta.guardrails.max_repairs} repair attempts · read-only database role.
                  </p>
                )}
              </div>
            )}
            {thread.map((r) => (
              <RunCard key={r.run_id} record={r} busy={busy} onAsk={(q) => void ask(q)} />
            ))}
            {pending && (
              <article className="card run run-pending" aria-busy="true">
                <h3 className="run-question">{pending}</h3>
                <p className="muted"><span className="spinner" aria-hidden="true" /> Planning, validating and running…</p>
              </article>
            )}
            <div ref={endRef} />
          </div>

          <form className="composer" onSubmit={(e) => { e.preventDefault(); void ask(question); }}>
            {askError && <p className="banner banner-error" role="alert">{askError}</p>}
            <label htmlFor="question" className="sr-only">Question</label>
            <textarea id="question" value={question} maxLength={maxChars} rows={2} disabled={busy}
              placeholder={thread.length ? "Ask a follow-up, or a new question…" : "e.g. Which categories had the greatest net revenue last quarter?"}
              onChange={(e) => setQuestion(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void ask(question);
                }
              }} />
            <div className="composer-bar">
              <span className="muted small">
                {conversationId ? "Follow-ups use the previous answer as context." : "New conversation."} Enter to send,
                Shift+Enter for a new line · {question.length}/{maxChars}
              </span>
              <div className="composer-actions">
                <button type="button" className="secondary" onClick={newConversation} disabled={busy || thread.length === 0}>
                  New conversation
                </button>
                <button type="submit" className="primary" disabled={busy || !question.trim()}>
                  {busy ? "Running…" : "Ask"}
                </button>
              </div>
            </div>
          </form>
        </main>
      </div>
    </div>
  );
}
