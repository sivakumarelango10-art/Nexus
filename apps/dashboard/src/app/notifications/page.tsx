"use client";

import { useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { Stamp } from "@/components/Stamp";
import { StatusPill } from "@/components/StatusPill";
import { ApiError, notificationAction, type NotificationAction } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import {
  blockedLabel, clip, deliveryLabel, recentlyRequested, slotTime, sortNotifications,
} from "@/lib/notifications";
import type {
  CycleRow, NotificationRow, NotificationSummary, RecoveryPlan, Severity,
} from "@/lib/types";
import { useApi } from "@/lib/use-api";

type Filter = "unread" | "all";

const SEVERITIES: Severity[] = ["CRITICAL", "ERROR", "WARNING"];
const KNOWN_CHANNELS = ["dashboard", "desktop", "email", "telegram"] as const;

function SeverityPill({ value }: { value: Severity }) {
  return <span className={`sev sev-${value}`}>{value}</span>;
}

function NotificationItem({ row, busy, onAck }: {
  row: NotificationRow; busy: boolean; onAck: (id: number) => void;
}) {
  const read = row.acknowledged_at !== null;
  return (
    <li className="notif" data-notification={row.id} data-read={read || undefined}>
      <SeverityPill value={row.severity} />
      <div className="notif-body">
        <span className="notif-title">
          {clip(row.title, 160)}
          {row.occurrences > 1 ? <span className="tag num">{`×${row.occurrences}`}</span> : null}
        </span>
        {row.message ? <p className="notif-msg">{clip(row.message, 600)}</p> : null}
        <span className="notif-meta">
          <span>{row.category.replace(/_/g, " ")}</span>
          {row.repository ? <span title={row.repository}>{row.repository}</span> : null}
          {row.job_id !== null ? <span className="num">{`job #${row.job_id}`}</span> : null}
          <span>{`via ${row.source}`}</span>
        </span>
      </div>
      <span className="notif-delivery" title={deliveryLabel(row)}>
        {row.deliveries.length === 0 ? "dashboard only" : row.deliveries.map((d) => (
          <span key={d.channel} className={`pill pill-${d.status}`}
            title={d.last_error ?? d.receipt ?? undefined}>
            {`${d.channel} ${d.status}${d.attempts > 1 ? ` ×${d.attempts}` : ""}`}
          </span>
        ))}
      </span>
      <div className="notif-side">
        <Stamp at={row.last_seen_at} />
        {read ? <StatusPill value="acknowledged" /> : (
          <button type="button" className="btn btn-sm" disabled={busy}
            onClick={() => onAck(row.id)} aria-label={`Acknowledge: ${clip(row.title, 80)}`}>
            Acknowledge</button>
        )}
      </div>
    </li>
  );
}

function RecoveryPanel({ refreshKey }: { refreshKey: string }) {
  const now = useNow();
  const [revision, setRevision] = useState(0);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const plan = useApi<RecoveryPlan>("/api/cycles/recovery", `${refreshKey}:${revision}`);
  const data = plan.data;
  const slot = data?.recommended_slot ?? null;
  const cooling = recentlyRequested(data?.requested_at ?? null, now);

  async function recover() {
    setBusy(true);
    setMessage("");
    try {
      await notificationAction({ action: "recover-cycle" });
      setMessage(`Catch-up cycle for ${slot ?? "the missed slot"} started. Progress shows under `
        + "Nightly cycle runs and in Notifications.");
    } catch (err) {
      const status = (err as { status?: number }).status;
      setMessage(status === 429 ? "A catch-up was just requested. Wait two minutes."
        : status === 409 ? "Nothing can be caught up now (see the reasons below)."
          : "Could not start the catch-up cycle. Check that the NEXUS API is running.");
    } finally {
      setBusy(false);
      setConfirming(false);
      setRevision((r) => r + 1);
    }
  }

  const action = confirming ? (
    <div className="head-actions">
      <button type="button" className="btn btn-sm btn-resume" disabled={busy}
        onClick={recover}>{`Confirm: catch up ${slot ?? ""}`}</button>
      <button type="button" className="btn btn-sm" disabled={busy}
        onClick={() => setConfirming(false)}>Cancel</button>
    </div>
  ) : (
    <button type="button" className="btn btn-sm" disabled={busy || !slot || cooling}
      onClick={() => setConfirming(true)}>Run missed cycle</button>
  );

  return (
    <Panel id="recovery" title="Missed-run recovery" className="span-3" index={3}
      actions={action}>
      <p className="action-status" role="status">{message}</p>
      {plan.status === "loading" ? <Skeleton rows={3} /> : plan.status === "error"
        ? <Empty>{`Could not load the recovery plan (${plan.error}).`}</Empty> : (
          <>
            <p className="note muted recovery-summary">
              {data?.auto_recover_enabled
                ? `Automatic catch-up is on. A missed, failed or cut-off run is repeated up to `
                  + `${data.max_attempts ?? 3} times, ${data.retry_minutes ?? 30} minutes apart, `
                  + `within ${data.catchup_hours} hours of its scheduled time, when the PC is on `
                  + `mains power or above ${data.min_battery_percent ?? 50}% battery and online.`
                : "Automatic catch-up is off: a missed run is reported, and you start the catch-up here."}
              {data?.emergency_stop ? " Emergency stop is on." : ""}
              {data?.cycle_running ? " A cycle is running now." : ""}
              {cooling ? " Catch-up requested." : ""}
            </p>
            {data && data.missed_slots.length === 0 && data.interrupted_runs.length === 0
              ? <Empty>No missed or interrupted runs in the last 7 days.</Empty> : (
                <ul className="rows">
                  {data?.missed_slots.map((m) => (
                    <li key={m.slot_date} className="row recovery-row" data-slot={m.slot_date}>
                      <StatusPill value={m.blocked_reason === "attempts_exhausted"
                        || m.blocked_reason === "outside_catchup_window" ? "blocked"
                        : m.kind ?? "missed"} />
                      <span className="row-main" data-mask="">
                        {`${slotTime(m.scheduled_at)} run ${m.kind === "failed" ? "failed"
                          : m.kind === "interrupted" ? "was cut off" : "did not start"}`}</span>
                      <span className="row-sub" title={m.attempts !== undefined
                        ? `${m.attempts} of ${m.max_attempts ?? 3} catch-up tries used` : undefined}>
                        {blockedLabel(m.blocked_reason)}
                        {m.attempts ? `, try ${m.attempts} of ${m.max_attempts ?? 3} done` : ""}</span>
                      <span className="row-sub" data-mask="">
                        {`catch up until ${slotTime(m.catchup_until)}`}</span>
                    </li>
                  ))}
                  {data?.interrupted_runs.map((r) => (
                    <li key={`run-${r.run_id}`} className="row recovery-row">
                      <StatusPill value="interrupted" />
                      <span className="row-main">{`Cycle #${r.run_id} (${r.trigger}) was cut off`}</span>
                      <span className="row-sub">not counted as successful</span>
                      <Stamp at={r.started_at} />
                    </li>
                  ))}
                </ul>
              )}
          </>
        )}
    </Panel>
  );
}

export default function Notifications() {
  const { state } = useLive();
  const [filter, setFilter] = useState<Filter>("unread");
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  const live = state?.notifications;
  const key = `${revision}:${live?.unread ?? "-"}:${live?.highest ?? "-"}`;
  const list = useApi<NotificationRow[]>(`/api/notifications?status=${filter}&limit=100`, key);
  const summary = useApi<NotificationSummary>("/api/notifications/summary", key);
  const cycles = useApi<CycleRow[]>("/api/cycles?limit=10", key);
  const counts = summary.data ?? live;

  async function run(body: NotificationAction, done: string) {
    setBusy(true);
    setMessage("");
    try {
      await notificationAction(body);
      setMessage(done);
    } catch (err) {
      // say what actually failed: a refused request is not a stopped API
      setMessage(err instanceof ApiError && err.status !== 502
        ? `Action refused: ${err.message}.`
        : "Action failed: the NEXUS API did not answer. Check that it is running.");
    } finally {
      setBusy(false);
      setRevision((r) => r + 1);
    }
  }

  const rows = list.data ? sortNotifications(list.data) : [];
  const channels = summary.data?.channels ?? {};

  return (
    <div className="grid">
      <div className="kpis" role="list">
        {[
          { label: "Unread", value: counts?.unread },
          ...SEVERITIES.map((s) => ({ label: s.charAt(0) + s.slice(1).toLowerCase(),
            value: counts ? counts.by_severity[s] ?? 0 : undefined })),
        ].map((k) => (
          <div className="kpi" role="listitem" key={k.label}>
            <span className="kpi-label">{k.label}</span>
            <span className="kpi-value num">{k.value ?? "—"}</span>
          </div>
        ))}
      </div>

      <Panel id="notifications" title="Notification centre" className="span-3"
        actions={
          <div className="head-actions">
            <div className="seg" role="group" aria-label="Show">
              {(["unread", "all"] as const).map((f) => (
                <button key={f} type="button" aria-pressed={filter === f}
                  onClick={() => setFilter(f)}>{f === "unread" ? "Unread" : "All"}</button>
              ))}
            </div>
            <button type="button" className="btn btn-sm" disabled={busy || !counts?.unread}
              onClick={() => run({ action: "ack-all" }, "All notifications acknowledged.")}>
              Acknowledge all</button>
            <button type="button" className="btn btn-sm" disabled={busy}
              onClick={() => run({ action: "test" }, "Test notification sent.")}>
              Send test alert</button>
          </div>
        }>
        <p className="action-status" role="status">{message}</p>
        <div className="scroll tall">
          {list.status === "loading" ? <Skeleton /> : list.status === "error"
            ? <Empty>{`Could not load notifications (${list.error}).`}</Empty>
            : rows.length === 0
              ? <Empty>{filter === "unread" ? "Nothing needs your attention."
                : "No notifications yet."}</Empty>
              : (
                <ul className="rows">
                  {rows.map((row) => (
                    <NotificationItem key={row.id} row={row} busy={busy}
                      onAck={(id) => run({ action: "ack", id }, "Notification acknowledged.")} />
                  ))}
                </ul>
              )}
        </div>
      </Panel>

      <Panel id="cycles" title="Nightly cycle runs" className="span-2" index={1}>
        <div className="scroll" tabIndex={0} role="region" aria-label="Nightly cycle runs">
          {cycles.status === "loading" ? <Skeleton /> : cycles.status === "error"
            ? <Empty>{`Could not load cycle runs (${cycles.error}).`}</Empty>
            : cycles.data.length === 0 ? <Empty>No cycle has run yet.</Empty> : (
              <ul className="rows">
                {cycles.data.map((c) => (
                  <li key={c.id} className="row cycle-row" data-cycle={c.id}>
                    <StatusPill value={c.status} />
                    <span className="row-main">{`${c.trigger === "recovery" ? "Catch-up"
                      : c.trigger === "scheduled" ? "Scheduled" : "Manual"} run #${c.id}`}</span>
                    <span className="row-sub" title={c.error || undefined}>
                      {c.error ? clip(c.error, 90) : c.summary.jobs
                        ? Object.entries(c.summary.jobs).map(([k, v]) => `${k} ${v}`).join(" · ")
                        : c.finished_at ? "no jobs" : "in progress"}
                    </span>
                    <Stamp at={c.started_at} />
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>

      <Panel id="channels" title="Delivery channels" index={2}>
        {summary.status === "loading" ? <Skeleton rows={4} /> : summary.status === "error"
          ? <Empty>{`Could not load the channels (${summary.error}).`}</Empty> : (
          <dl className="facts">
            {KNOWN_CHANNELS.map((name) => (
              <div key={name} style={{ display: "contents" }}>
                <dt style={{ textTransform: "capitalize" }}>{name}</dt>
                <dd>{channels[name] ? (name === "dashboard" ? "always on · all severities"
                  : `on · ${channels[name]} and above`) : "off"}</dd>
              </div>
            ))}
            <dt>Muted</dt>
            <dd>{summary.data?.muted?.length ? summary.data.muted.join(", ") : "none"}</dd>
          </dl>
        )}
        <p className="note muted">Channels are set in <code>.env</code>; secrets stay in the
          environment or Windows Credential Manager (<code>nexus keys</code>).</p>
      </Panel>

      <RecoveryPanel refreshKey={key} />
    </div>
  );
}
