"use client";

import Link from "next/link";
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

/** What the owner should look at today: emergency stop, waiting approvals, then unread
 *  notifications, most severe first. */
function NeedsAttention({ refreshKey }: { refreshKey: string }) {
  const { state } = useLive();
  const list = useApi<NotificationRow[]>("/api/notifications?status=unread&limit=20", refreshKey);
  if (list.status === "loading" || (!state && list.status === "ok")) return <Skeleton rows={5} />;
  const pending = state?.autonomy?.pending_approvals ?? 0;
  const rows = list.status === "ok" ? sortNotifications(list.data).slice(0, 6) : [];
  const failed = list.status === "error"
    ? `Notifications did not load (${list.error}). Check that the NEXUS API is running.` : null;
  if (!state?.stop && !pending && rows.length === 0) {
    return <Empty>{failed ?? "Nothing needs your attention."}</Empty>;
  }
  return (
    <ul className="rows attention">
      {state?.stop ? (
        <li className="row attention-row">
          <span className="sev sev-ERROR">stopped</span>
          <Link className="row-main" href="/autonomy">Emergency stop is on: agents are paused</Link>
        </li>
      ) : null}
      {pending ? (
        <li className="row attention-row">
          <span className="sev sev-WARNING">approve</span>
          <Link className="row-main" href="/autonomy">
            {`${pending} ${pending === 1 ? "action is" : "actions are"} waiting for your approval`}</Link>
        </li>
      ) : null}
      {failed ? <li><p className="field-error" role="alert">{failed}</p></li> : null}
      {rows.map((n) => (
        <li key={n.id} className="row attention-row" data-severity={n.severity}>
          <span className={`sev sev-${n.severity}`}>{n.severity.toLowerCase()}</span>
          <Link className="row-main" href="/notifications" title={n.title}>{clip(n.title, 90)}</Link>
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
        <li key={c.name} className="row row-grow">
          <StatusPill value={c.status} />
          <span className="row-main">{c.name}</span>
          <span className="row-sub row-wide">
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
          { label: "Repositories", value: p?.repositories, decimals: 0, href: "/repositories" },
          { label: "Average health", value: p?.average_health, decimals: 1, href: "/repositories" },
          { label: "Jobs running", value: state ? state.queue.running ?? 0 : null, decimals: 0,
            href: "/tasks" },
          { label: "Fixes merged", value: merged, decimals: 0, href: "/tasks" },
        ].map((k) => (
          <div role="listitem" key={k.label}>
            <Link className="kpi" href={k.href}>
              <span className="kpi-label">{k.label}</span>
              <span className="kpi-value"><AnimatedNumber value={k.value} decimals={k.decimals} /></span>
            </Link>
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
        <div className="scroll" tabIndex={0} role="region" aria-label="Platform health"><PlatformHealth /></div>
      </Panel>
      <Panel id="categories" title="Portfolio by category" index={5}>
        <div className="scroll">
          {!state ? <Skeleton /> : categories.length === 0
            ? <Empty>No repositories yet. Run `nexus discover` to find them.</Empty> : (
              <ul className="bars">
                {categories.map(([name, n]) => (
                  <li key={name}>
                    <Link className="bar-row" href={`/repositories?q=${encodeURIComponent(
                      name.replace(/_/g, " "))}`}>
                      <span className="bar-label">{name.replace(/_/g, " ")}</span>
                      <span className="bar-track">
                        <span className="bar-fill" style={{ "--v": n / maxCat } as CSSProperties} />
                      </span>
                      <span className="bar-value num">{n}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
    </div>
  );
}
