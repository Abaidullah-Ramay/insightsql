// Browser-side API client. All calls go through the same-origin proxy at /api (app/api/[...path]/route.ts).

import type { Example, Meta, MetricDef, RunRecord, RunSummary, TableDef } from "./types";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(0, "network_error", "Could not reach the InsightSQL server.");
  }
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const err = (body as { error?: { code?: string; message?: string } } | null)?.error;
    throw new ApiError(response.status, err?.code ?? "http_error", err?.message ?? `Request failed (${response.status}).`);
  }
  return body as T;
}

export const api = {
  meta: () => request<Meta>("/meta"),
  ready: () => request<{ ready: boolean }>("/readyz"),
  metrics: () => request<{ metrics: MetricDef[] }>("/metrics").then((b) => b.metrics),
  schema: () => request<{ tables: TableDef[] }>("/schema").then((b) => b.tables),
  examples: () => request<{ examples: Example[] }>("/examples").then((b) => b.examples),
  recentRuns: () => request<{ runs: RunSummary[] }>("/runs?limit=25").then((b) => b.runs),
  ask: (question: string, conversationId: string | null) =>
    request<RunRecord>("/questions", {
      method: "POST",
      body: JSON.stringify(conversationId ? { question, conversation_id: conversationId } : { question }),
    }),
};
