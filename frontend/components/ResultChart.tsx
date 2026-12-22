"use client";

import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { formatTick, formatValue } from "@/lib/format";
import type { Cell, ChartSpec, RunRecord } from "@/lib/types";

// Categorical slots in fixed order (validated reference palette). Colors are assigned to series *names* sorted
// alphabetically, so an entity keeps its color regardless of rank or which other series are present.
const SERIES = ["var(--series-1)", "var(--series-2)", "var(--series-3)", "var(--series-4)", "var(--series-5)",
  "var(--series-6)", "var(--series-7)", "var(--series-8)"];
const MAX_SERIES = SERIES.length;

type Row = Record<string, Cell>;

function toObjects(record: RunRecord): Row[] {
  const cols = record.result?.columns.map((c) => c.name) ?? [];
  return (record.result?.rows ?? []).map((r) => Object.fromEntries(cols.map((c, i) => [c, r[i] ?? null])));
}

export function KpiTile({ record, chart }: { record: RunRecord; chart: ChartSpec }) {
  const value = toObjects(record)[0]?.[chart.y ?? ""] ?? null;
  return (
    <div className="kpi" role="group" aria-label={`${chart.y_label}: ${formatValue(value, chart.unit)}`}>
      <span className="kpi-label">{chart.y_label}</span>
      <span className="kpi-value">{formatValue(value, chart.unit)}</span>
      {record.time_window && <span className="kpi-sub">{record.time_window.display}</span>}
    </div>
  );
}

function tooltipFormatter(unit: ChartSpec["unit"]) {
  return (value: unknown) => formatValue(typeof value === "number" ? value : null, unit);
}

export function ResultChart({ record }: { record: RunRecord }) {
  const chart = record.chart;
  if (!chart || !record.result || record.result.row_count === 0 || !chart.y) return null;
  if (chart.type === "kpi") return <KpiTile record={record} chart={chart} />;
  const rows = toObjects(record);
  const y = chart.y;
  const unit = chart.unit;

  if (chart.type === "bar" && chart.x) {
    const x = chart.x;
    const height = Math.max(140, rows.length * 34 + 40);
    return (
      <figure className="chart" aria-label={`Bar chart of ${chart.y_label} by ${chart.x_label}`}>
        <ResponsiveContainer width="100%" height={height}>
          <BarChart data={rows} layout="vertical" margin={{ top: 4, right: 24, bottom: 4, left: 8 }} barCategoryGap={8}>
            <CartesianGrid horizontal={false} stroke="var(--grid)" />
            <XAxis type="number" tickFormatter={(v: number) => formatTick(v, unit)} stroke="var(--axis)"
              tick={{ fill: "var(--text-secondary)", fontSize: 12 }} />
            <YAxis type="category" dataKey={x} width={150} stroke="var(--axis)" interval={0}
              tick={{ fill: "var(--text-primary)", fontSize: 12 }} />
            <Tooltip formatter={tooltipFormatter(unit)} cursor={{ fill: "var(--hover)" }}
              contentStyle={{ background: "var(--surface-2)", border: "1px solid var(--border)", borderRadius: 8 }} />
            <Bar dataKey={y} name={chart.y_label ?? y} fill="var(--series-1)" maxBarSize={24} radius={[0, 4, 4, 0]}
              isAnimationActive={false} />
          </BarChart>
        </ResponsiveContainer>
      </figure>
    );
  }

  if (chart.type === "line" && chart.x) {
    const x = chart.x;
    // Period labels (YYYY-MM, YYYY-"Q"Q) sort chronologically as strings; row order may follow a ranking.
    const byPeriod = (a: Row, b: Row) => String(a[x]).localeCompare(String(b[x]));
    let data: Row[] = [...rows].sort(byPeriod);
    let seriesNames: string[] = [];
    if (chart.series) {
      const s = chart.series;
      seriesNames = [...new Set(rows.map((r) => String(r[s])))].sort();
      if (seriesNames.length > MAX_SERIES) {
        return <p className="muted">{seriesNames.length} series is too many to chart legibly; see the table below.</p>;
      }
      const byX = new Map<string, Row>();
      for (const r of rows) {
        const key = String(r[x]);
        const entry = byX.get(key) ?? { [x]: key };
        entry[String(r[s])] = r[y] ?? null;
        byX.set(key, entry);
      }
      data = [...byX.values()].sort(byPeriod);
    }
    return (
      <figure className="chart" aria-label={`Line chart of ${chart.y_label} by ${chart.x_label}`}>
        <ResponsiveContainer width="100%" height={280}>
          <LineChart data={data} margin={{ top: 8, right: 24, bottom: 4, left: 8 }}>
            <CartesianGrid vertical={false} stroke="var(--grid)" />
            <XAxis dataKey={x} stroke="var(--axis)" tick={{ fill: "var(--text-secondary)", fontSize: 12 }} />
            <YAxis tickFormatter={(v: number) => formatTick(v, unit)} stroke="var(--axis)" width={64}
              tick={{ fill: "var(--text-secondary)", fontSize: 12 }} />
            <Tooltip formatter={tooltipFormatter(unit)} cursor={{ stroke: "var(--axis)" }}
              contentStyle={{ background: "var(--surface-2)", border: "1px solid var(--border)", borderRadius: 8 }} />
            {seriesNames.length > 0 && <Legend wrapperStyle={{ fontSize: 12, color: "var(--text-primary)" }} />}
            {seriesNames.length > 0
              ? seriesNames.map((name, i) => (
                  <Line key={name} type="monotone" dataKey={name} stroke={SERIES[i]} strokeWidth={2} dot={false}
                    activeDot={{ r: 4 }} isAnimationActive={false} connectNulls />
                ))
              : <Line type="monotone" dataKey={y} name={chart.y_label ?? y} stroke="var(--series-1)" strokeWidth={2}
                  dot={{ r: 4 }} activeDot={{ r: 6 }} isAnimationActive={false} />}
          </LineChart>
        </ResponsiveContainer>
      </figure>
    );
  }
  return null;
}
