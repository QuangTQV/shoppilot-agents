"use client";
import { ReactNode, useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";

export function cell(v: unknown): ReactNode {
  if (v === null || v === undefined) return <span className="muted">—</span>;
  if (typeof v === "boolean") return v ? "✓" : "";
  if (typeof v === "object") return <pre>{JSON.stringify(v, null, 1)}</pre>;
  return String(v);
}

export function Table({
  rows,
  columns,
  actions,
}: {
  rows: Record<string, any>[];
  columns?: string[];
  actions?: (row: Record<string, any>) => ReactNode;
}) {
  if (!rows.length) return <p className="muted">Không có dữ liệu.</p>;
  const cols = columns ?? Object.keys(rows[0]);
  return (
    <table>
      <thead>
        <tr>
          {cols.map((c) => <th key={c}>{c}</th>)}
          {actions && <th />}
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={r.id ?? i}>
            {cols.map((c) => <td key={c}>{cell(r[c])}</td>)}
            {actions && <td>{actions(r)}</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function useLoad<T>(path: string | null) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState("");
  const reload = useCallback(() => {
    if (!path) return;
    setErr("");
    api<T>(path).then(setData).catch((e) => setErr(e.message));
  }, [path]);
  useEffect(reload, [reload]);
  return { data, err, reload };
}
