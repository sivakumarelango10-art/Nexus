"use client";

import { relativeTime } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import type { JobRow, RepairRow } from "@/lib/types";
import { StatusPill } from "./StatusPill";

export function Skeleton({ rows = 6 }: { rows?: number }) {
  return (
    <ul className="rows" aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }, (_, i) => <li key={i} className="row skeleton" />)}
    </ul>
  );
}

export function Empty({ children }: { children: string }) {
  return <p className="empty">{children}</p>;
}

export function JobList({ jobs }: { jobs: JobRow[] }) {
  const now = useNow();
  if (jobs.length === 0) return <Empty>No jobs yet. Run `nexus cycle` to start the agent.</Empty>;
  return (
    <ul className="rows">
      {jobs.map((j) => (
        <li key={j.id} className="row">
          <StatusPill value={j.status} />
          <span className="row-main">{j.kind.replace(/_/g, " ")}</span>
          <span className="row-sub">{j.target ?? "all repositories"}</span>
          <span className="ts">{now ? relativeTime(j.updated_at, now) : ""}</span>
        </li>
      ))}
    </ul>
  );
}

export function RepairList({ repairs }: { repairs: RepairRow[] }) {
  const now = useNow();
  if (repairs.length === 0) return <Empty>No repairs yet.</Empty>;
  return (
    <ul className="rows">
      {repairs.map((r) => (
        <li key={r.id} className="row">
          <StatusPill value={r.status} />
          <span className="row-main" title={r.repository ?? undefined}>
            {r.repository?.split("/")[1] ?? "—"}</span>
          <span className="row-sub">risk {r.risk ?? "—"}
            {r.pr_url ? <> · <a href={r.pr_url} target="_blank" rel="noreferrer">PR</a></> : null}
          </span>
          <span className="ts">{now ? relativeTime(r.updated_at, now) : ""}</span>
        </li>
      ))}
    </ul>
  );
}
