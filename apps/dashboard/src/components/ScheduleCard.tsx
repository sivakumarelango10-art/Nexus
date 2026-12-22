"use client";

import type { CSSProperties } from "react";
import { useNow } from "@/lib/client-stores";
import { blockedLabel } from "@/lib/notifications";
import {
  duration, fullIst, istDay, istMinuteOfDay, nextIstTime, parseApiTime, parseCycleTime, stamp,
} from "@/lib/time";
import type { Contributions, CycleRow, MissedSlot, RecoveryPlan } from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { Stamp } from "./Stamp";
import { StatusPill } from "./StatusPill";

const R = 88; // dial radius in SVG units (viewBox 220 x 220, centre 110)
const C = 110;

/** Angle on a 24-hour dial: midnight at the top, clockwise. */
function point(minute: number, radius: number): [number, number] {
  const a = (minute / 1440) * 2 * Math.PI - Math.PI / 2;
  // rounded: server and browser maths differ in the last digits (hydration must match)
  return [Math.round((C + radius * Math.cos(a)) * 100) / 100,
    Math.round((C + radius * Math.sin(a)) * 100) / 100];
}

function arc(fromMin: number, toMin: number, radius: number): string {
  const span = ((toMin - fromMin) % 1440 + 1440) % 1440;
  const [x1, y1] = point(fromMin, radius);
  const [x2, y2] = point(fromMin + span, radius);
  return `M ${x1} ${y1} A ${radius} ${radius} 0 ${span > 720 ? 1 : 0} 1 ${x2} ${y2}`;
}

const RUN_TONE: Record<string, string> = {
  succeeded: "good", failed: "bad", interrupted: "bad", running: "live", skipped: "quiet",
};

/** 24-hour IST dial: the scheduled slot, its catch-up window, today's runs and the time now. */
function DayDial({ now, slotMin, graceMin, catchupMin, runs }: {
  now: number | null; slotMin: number; graceMin: number; catchupMin: number;
  runs: CycleRow[];
}) {
  const nowMin = now ? istMinuteOfDay(now) : null;
  const dayStart = now ? now - (nowMin ?? 0) * 60_000 : 0;
  const todays = now ? runs.filter((r) => parseApiTime(r.started_at) >= dayStart - 2 * 3600_000)
    : [];
  const [sx, sy] = point(slotMin, R);
  const handStyle = { "--turn": `${((nowMin ?? 0) / 1440) * 360}deg` } as CSSProperties;
  return (
    <svg className="dial" viewBox="0 0 220 220" role="img" data-mask=""
      aria-label="24-hour India time dial: the daily run, its catch-up window, today's runs and the time now">
      <circle className="dial-face" cx={C} cy={C} r={R + 14} />
      <circle className="dial-track" cx={C} cy={C} r={R} />
      {Array.from({ length: 24 }, (_, h) => {
        const [x1, y1] = point(h * 60, R - (h % 6 === 0 ? 9 : 5));
        const [x2, y2] = point(h * 60, R - 1);
        return <line key={h} className={h % 6 === 0 ? "dial-tick major" : "dial-tick"}
          x1={x1} y1={y1} x2={x2} y2={y2} />;
      })}
      {[["12 AM", 0], ["6 AM", 360], ["12 PM", 720], ["6 PM", 1080]].map(([label, m]) => {
        const [x, y] = point(m as number, R - 22);
        return <text key={label} className="dial-hour" x={x} y={y} textAnchor="middle"
          dominantBaseline="central">{label}</text>;
      })}
      <path className="dial-catchup" d={arc(slotMin + graceMin, slotMin + catchupMin, R)} />
      <path className="dial-grace" d={arc(slotMin, slotMin + graceMin, R)} />
      <circle className="dial-slot" cx={sx} cy={sy} r={6} />
      {todays.map((r) => {
        const [x, y] = point(istMinuteOfDay(parseApiTime(r.started_at)), R + 9);
        return <circle key={r.id} className={`dial-run tone-${RUN_TONE[r.status] ?? "quiet"}`}
          cx={x} cy={y} r={3.5} />;
      })}
      {nowMin !== null ? (
        <g className="dial-hand" style={handStyle}>
          <line x1={C} y1={C} x2={C} y2={C - R + 4} />
          <circle cx={C} cy={C} r={4} />
        </g>
      ) : null}
    </svg>
  );
}

function catchUpLine(plan: RecoveryPlan | null | undefined, now: number | null): {
  tone: string; text: string; detail: string;
} {
  if (!plan) return { tone: "quiet", text: "Checking…", detail: "" };
  if (!plan.auto_recover_enabled) {
    return { tone: "warn", text: "Automatic catch-up is off",
      detail: "A missed run is reported but not repeated." };
  }
  if (plan.emergency_stop) {
    return { tone: "bad", text: "Emergency stop is on", detail: "No cycle starts until you resume." };
  }
  const open: MissedSlot | undefined = [...plan.missed_slots].reverse()
    .find((m) => m.eligible || m.waiting || m.blocked_reason === "attempts_exhausted");
  if (plan.cycle_running) {
    return { tone: "live", text: "A cycle is running now", detail: open
      ? `Catching up the ${open.slot_date} run.` : "Progress shows under Recent runs." };
  }
  if (!open) {
    return { tone: "good", text: "Nothing to catch up",
      detail: "Every run in the last 7 days completed or is still in its grace period." };
  }
  const day = stamp(parseApiTime(open.scheduled_at), now ?? Date.now());
  const what = open.kind === "failed" ? "failed" : open.kind === "interrupted" ? "was cut off"
    : "did not start";
  if (open.blocked_reason === "attempts_exhausted") {
    return { tone: "bad", text: `${day}: the run ${what}`,
      detail: `Gave up after ${open.attempts ?? 0} tries. Run \`nexus cycle\` after checking the error.` };
  }
  if (open.eligible) {
    return { tone: "live", text: `${day}: the run ${what}`, detail: "Catch-up starts within minutes." };
  }
  const next = open.blocked_reason === "retry_wait" && open.next_attempt_at
    ? ` Next try ${stamp(parseApiTime(open.next_attempt_at), now ?? Date.now())}.` : "";
  return { tone: "warn", text: `${day}: the run ${what}`,
    detail: `Catch-up is ${blockedLabel(open.blocked_reason)}.${next} Possible until `
      + `${stamp(parseApiTime(open.catchup_until), now ?? Date.now())}.` };
}

function powerText(plan: RecoveryPlan | null | undefined): string {
  const c = plan?.conditions;
  if (!c) return "Checked before each catch-up";
  const power = c.on_mains === null ? "Power unknown" : c.on_mains ? "On mains power"
    : `On battery${c.battery_percent !== null ? ` at ${c.battery_percent}%` : ""}`;
  return `${power}, ${c.online ? "online" : "offline"}`;
}

/** Today's GitHub contribution, from the record the daily check keeps. */
export function contributionLine(data: Contributions | null, today: string | null): {
  tone: string; text: string; detail: string;
} {
  if (!data || !today) return { tone: "quiet", text: "Checking…", detail: "" };
  if (!data.enabled) {
    return { tone: "warn", text: "The daily check is off",
      detail: "Set NEXUS_DAILY_CHECK=true to turn it on." };
  }
  const day = data.days.find((d) => d.day === today);
  if (!day) return { tone: "quiet", text: "Not checked yet today", detail: "" };
  if (day.state === "fulfilled") {
    const parts = [[day.commits ?? 0, "commit"], [day.pull_requests ?? 0, "pull request"]]
      .filter(([n]) => n).map(([n, what]) => `${n} ${what}${n === 1 ? "" : "s"}`);
    return { tone: "good", text: "Done for today", detail: parts.join(" and ") };
  }
  if (day.state === "waiting") {
    return { tone: "warn", text: "Waiting for the internet", detail: day.reason ?? "" };
  }
  return { tone: "warn", text: "Nothing on GitHub yet today", detail: day.reason ?? "" };
}

/** The nightly cycle: when it is next, how the last one went, today's contribution and catch-up. */
export function ScheduleCard({ refreshKey }: { refreshKey: string }) {
  const now = useNow();
  const minute = now ? Math.floor(now / 60_000) : 0;
  const plan = useApi<RecoveryPlan>("/api/cycles/recovery", `${refreshKey}:${minute}`);
  const cycles = useApi<CycleRow[]>("/api/cycles?limit=12", `${refreshKey}:${minute}`);
  const contributions = useApi<Contributions>("/api/contributions?limit=2",
    `${refreshKey}:${minute}`);
  const at = parseCycleTime(plan.data?.scheduled_time);
  const slotMin = at.hour * 60 + at.minute;
  // Nothing until the real schedule is known: a guessed time would be wrong and then jump.
  const next = now && plan.data ? nextIstTime(now, at) : null;
  const last = cycles.data?.find((c) => c.status !== "skipped");
  const line = catchUpLine(plan.data, now);
  const runs = cycles.data ?? [];
  const today = contributions.status === "error"
    ? { tone: "quiet", text: "Not available", detail: contributions.error }
    : contributionLine(contributions.data, now ? istDay(now) : null);

  return (
    <section className="schedule" aria-labelledby="schedule-title" data-panel="schedule">
      <DayDial now={now} slotMin={slotMin} graceMin={(plan.data?.grace_hours ?? 1) * 60}
        catchupMin={(plan.data?.catchup_hours ?? 23) * 60} runs={runs} />
      <div className="schedule-body">
        <h2 id="schedule-title" className="schedule-title">Nightly cycle</h2>
        <p className="schedule-next" data-mask="">
          <span className="schedule-when num">
            {next ? stamp(next, now as number) : ""}</span>
          <span className="schedule-in">
            {next && now ? `in ${duration(next - now)}` : ""}</span>
        </p>
        <dl className="schedule-facts">
          <dt>Last run</dt>
          <dd className="schedule-last">
            {last ? <>
              <StatusPill value={last.status} />
              <span>{last.trigger === "recovery" ? "catch-up" : last.trigger}</span>
              <Stamp at={last.started_at} />
            </> : cycles.status === "loading" ? "" : "No run yet"}
          </dd>
          <dt>Contribution</dt>
          <dd>
            <span className={`state-line tone-${today.tone}`} data-mask="">{today.text}</span>
            <span className="state-detail" data-mask="" title={today.detail}>{today.detail}</span>
          </dd>
          <dt>Catch-up</dt>
          <dd>
            <span className={`state-line tone-${line.tone}`} data-mask="">{line.text}</span>
            <span className="state-detail" data-mask="">{line.detail}</span>
          </dd>
          <dt>Conditions</dt>
          <dd className="muted" data-mask="">{powerText(plan.data)}</dd>
        </dl>
        <p className="schedule-legend" aria-hidden="true">
          <span className="key key-slot" />scheduled time
          <span className="key key-window" />catch-up window
          <span className="key key-run" />runs today
        </p>
        <p className="visually-hidden">{next ? `Next run ${fullIst(next)}.` : ""}</p>
      </div>
    </section>
  );
}
