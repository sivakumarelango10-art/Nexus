"use client";

import type { CSSProperties } from "react";
import { AnimatedNumber } from "@/components/AnimatedNumber";
import { Empty, JobList, RepairList, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { ScheduleCard } from "@/components/ScheduleCard";
import { Stamp } from "@/components/Stamp";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import { clip, sortNotifications } from "@/lib/notifications";
import type { DiagnosticsReport, NotificationRow } from "@/lib/types";
import { useApi } from "@/lib/use-api";

/** Unread notifications, most severe first: what the owner should look at today. */
function NeedsAttention({ refreshKey }: { refreshKey: string }) {
  const list = useApi<NotificationRow[]>("/api/notifications?status=unread&limit=20", refreshKey);
  if (list.status === "loading") return <Skeleton rows={5} />;
  if (list.status === "error") {
    return <Empty>{`Notifications did not load (${list.error}). Check that the NEXUS API is running.`}</Empty>;
  }
  const rows = sortNotifications(list.data).slice(0, 6);
  if (rows.length === 0) return <Empty>Nothing needs your attention.</Empty>;
  return (
    <ul className="rows attention">
      {rows.map((n) => (
        <li key={n.id} className="row attention-row" data-severity={n.severity}>
          <span className={`sev sev-${n.severity}`}>{n.severity.toLowerCase()}</span>
          <a className="row-main" href="/notifications" title={n.title}>{clip(n.title, 90)}</a>
          <Stamp at={n.last_seen_at} />
        </li>
      ))}
    </ul>
  );
}

/** The `nexus doctor` report, refreshed every minute (database and files only: cheap). */
function PlatformHealth() {
  const now = useNow();
  const report = useApi<DiagnosticsReport>("/api/diagnostics", now ? Math.floor(now / 60_000) : 0);
  if (report.status === "loading") return <Skeleton rows={5} />;
  if (report.status === "error") return <Empty>{`Health checks did not load (${report.error}). Run \`nexus doctor\` to see them.`}</Empty>;
  const shown = report.data.checks.filter((c) => c.status !== "ok");
  return (
    <ul className="rows" aria-label="Platform health checks">
      {(shown.length ? shown : report.data.checks.slice(0, 4)).map((c) => (
        <li key={c.name} className="row">
          <StatusPill value={c.status} />
          <span className="row-main">{c.name}</span>
          <span className="row-sub">
            {c.summary}
            {c.hint && c.status !== "ok" ? <span className="health-hint">{c.hint}</span> : null}
          </span>
        </li>
      ))}
      {shown.length ? null : <li className="row"><span className="row-sub">All {report.data.checks.length} checks passed.</span></li>}
    </ul>
  );
}

export default function Overview() {
  const { state } = useLive();
  const p = state?.portfolio;
  const merged = state?.repairs.filter((r) => r.status === "merged").length ?? null;
  const categories = Object.entries(p?.by_category ?? {});
  const maxCat = Math.max(1, ...categories.map(([, n]) => n));

  const n = state?.notifications;
  const refreshKey = `${n?.unread ?? "-"}:${n?.highest ?? "-"}:${state?.queue.running ?? "-"}`;

  return (
    <div className="grid">
      <ScheduleCard refreshKey={refreshKey} />
      <Panel id="attention" title="Needs attention" index={1} className="attention-panel">
        <div className="scroll short"><NeedsAttention refreshKey={refreshKey} /></div>
      </Panel>
      <div className="kpis" role="list">
        {[
          { label: "Repositories", value: p?.repositories, decimals: 0 },
          { label: "Average health", value: p?.average_health, decimals: 1 },
          { label: "Jobs running", value: state ? state.queue.running ?? 0 : null, decimals: 0 },
          { label: "Fixes merged", value: merged, decimals: 0 },
        ].map((k) => (
          <div className="kpi" role="listitem" key={k.label}>
            <span className="kpi-label">{k.label}</span>
            <span className="kpi-value"><AnimatedNumber value={k.value} decimals={k.decimals} /></span>
          </div>
        ))}
      </div>
      <Panel id="activity" title="Activity" index={2} className="span-2">
        <div className="scroll">{state ? <JobList jobs={state.jobs} /> : <Skeleton />}</div>
      </Panel>
      <Panel id="repairs" title="Autonomous repairs" index={3}>
        <div className="scroll">{state ? <RepairList repairs={state.repairs} /> : <Skeleton />}</div>
      </Panel>
      <Panel id="health" title="Platform health" index={4} className="span-2">
        <div className="scroll"><PlatformHealth /></div>
      </Panel>
      <Panel id="categories" title="Portfolio by category" index={5}>
        <ul className="bars scroll">
          {categories.map(([name, n]) => (
            <li key={name} className="bar-row">
              <span className="bar-label">{name.replace(/_/g, " ")}</span>
              <span className="bar-track">
                <span className="bar-fill" style={{ "--v": n / maxCat } as CSSProperties} />
              </span>
              <span className="bar-value num">{n}</span>
            </li>
          ))}
        </ul>
      </Panel>
    </div>
  );
}
