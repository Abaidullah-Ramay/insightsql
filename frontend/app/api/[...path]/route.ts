// Same-origin proxy to the FastAPI backend.
//
// Why a route handler instead of next.config rewrites: rewrites are resolved at build time, while the API location is
// deployment configuration. This handler reads INSIGHTSQL_API_URL at runtime (server-side only, never sent to the
// browser) and forwards only an explicit allowlist of read endpoints plus POST /questions.

import { NextRequest, NextResponse } from "next/server";

const API_URL = process.env.INSIGHTSQL_API_URL ?? "http://127.0.0.1:8103";
const TIMEOUT_MS = 120_000; // live planning can take a while; the backend enforces its own limits
const MAX_BODY_BYTES = 8_192;

const GET_ALLOWLIST = [/^meta$/, /^readyz$/, /^healthz$/, /^schema$/, /^metrics$/, /^examples$/, /^runs$/, /^runs\/[0-9a-f-]{36}$/];
const POST_ALLOWLIST = [/^questions$/];

function errorResponse(status: number, code: string, message: string) {
  return NextResponse.json({ error: { code, message } }, { status });
}

async function forward(request: NextRequest, path: string[], method: "GET" | "POST") {
  const joined = path.join("/");
  const allowlist = method === "GET" ? GET_ALLOWLIST : POST_ALLOWLIST;
  if (!allowlist.some((pattern) => pattern.test(joined))) {
    return errorResponse(404, "not_found", "Unknown endpoint.");
  }
  let body: string | undefined;
  if (method === "POST") {
    body = await request.text();
    if (body.length > MAX_BODY_BYTES) return errorResponse(413, "payload_too_large", "Request body is too large.");
  }
  const target = `${API_URL}/${joined}${request.nextUrl.search}`;
  try {
    const upstream = await fetch(target, {
      method,
      body,
      headers: { "Content-Type": "application/json" },
      signal: AbortSignal.timeout(TIMEOUT_MS),
      cache: "no-store",
    });
    const text = await upstream.text();
    return new NextResponse(text, {
      status: upstream.status,
      headers: { "Content-Type": upstream.headers.get("Content-Type") ?? "application/json" },
    });
  } catch {
    return errorResponse(502, "api_unreachable", "The InsightSQL API is not reachable. Is `uv run insightsql serve` running?");
  }
}

export async function GET(request: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await ctx.params).path, "GET");
}

export async function POST(request: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await ctx.params).path, "POST");
}
