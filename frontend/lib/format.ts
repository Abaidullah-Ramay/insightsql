import type { Cell, Unit } from "./types";

export function formatValue(value: Cell, unit: Unit | null | undefined): string {
  if (value === null || value === undefined) return "n/a";
  if (typeof value !== "number") return String(value);
  if (unit === "usd") {
    const abs = Math.abs(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return value < 0 ? `-$${abs}` : `$${abs}`;
  }
  if (unit === "percent") return `${value.toFixed(2)}%`;
  return Number.isInteger(value) ? value.toLocaleString("en-US") : value.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

/** Compact axis ticks: $12.3k, 4.5%, 1.2k. */
export function formatTick(value: number, unit: Unit | null | undefined): string {
  const compact = Math.abs(value) >= 1000 ? `${(value / 1000).toFixed(value % 1000 === 0 ? 0 : 1)}k` : `${value}`;
  if (unit === "usd") return `$${compact}`;
  if (unit === "percent") return `${value}%`;
  return compact;
}

export const UNIT_LABEL: Record<Unit, string> = { usd: "USD", count: "count", percent: "percent" };

export function shortId(id: string): string {
  return id.slice(0, 8);
}

export function humanize(key: string): string {
  return key.replace(/_/g, " ");
}
