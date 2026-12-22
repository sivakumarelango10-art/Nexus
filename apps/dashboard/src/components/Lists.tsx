"use client";

import Link from "next/link";
import type { JobRow, RepairRow } from "@/lib/types";
import { Stamp } from "./Stamp";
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
  if (jobs.length === 0) return <Empty>No jobs yet. They appear here when the 2:00 AM cycle runs, or run `nexus cycle` now.</Empty>;
  return (
    <ul className="rows">
      {jobs.map((j) => (
        <li key={j.id} className="row">
          <StatusPill value={j.status} />
          <span className="row-main">{j.kind.replace(/_/g, " ")}</span>
          <span className="row-sub" title={j.target ?? undefined}>{j.target
            ? <Link href={`/repositories?repo=${encodeURIComponent(j.target)}`}>{j.target}</Link>
            : "all repositories"}</span>
          <Stamp at={j.updated_at} />
        </li>
      ))}
    </ul>
  );
}

export function RepairList({ repairs }: { repairs: RepairRow[] }) {
  if (repairs.length === 0) return <Empty>No repairs yet.</Empty>;
  return (
    <ul className="rows">
      {repairs.map((r) => (
        <li key={r.id} className="item-row">
          <Link className="row-main" href={`/tasks?repair=${r.id}`} title={r.repository ?? undefined}>
            {r.repository?.split("/")[1] ?? `Repair #${r.id}`}</Link>
          <StatusPill value={r.status} />
          <span className="row-sub">{`risk ${r.risk ?? "not rated"}`}
            {r.pr_url ? <> · <a href={r.pr_url} target="_blank" rel="noreferrer">PR</a></> : null}
          </span>
          <Stamp at={r.updated_at} />
        </li>
      ))}
    </ul>
  );
}
