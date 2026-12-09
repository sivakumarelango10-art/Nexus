import { clock12, istParts, parseApiTime } from "./time";
import type { NotificationRow, Severity } from "./types";

export const SEVERITY_RANK: Record<Severity, number> = {
  INFO: 0, SUCCESS: 1, WARNING: 2, ERROR: 3, CRITICAL: 4,
};

/** Unacknowledged first, then most severe, then most recent. */
export function sortNotifications(rows: NotificationRow[]): NotificationRow[] {
  return [...rows].sort((a, b) =>
    Number(a.acknowledged_at !== null) - Number(b.acknowledged_at !== null)
    || SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity]
    || Date.parse(b.last_seen_at) - Date.parse(a.last_seen_at)
    || b.id - a.id);
}

/** "desktop sent", "email failed ×3" ... or "dashboard only" when nothing went out. */
export function deliveryLabel(row: NotificationRow): string {
  if (row.deliveries.length === 0) return "dashboard only";
  return row.deliveries.map((d) => `${d.channel} ${d.status}${d.attempts > 1
    ? ` ×${d.attempts}` : ""}`).join(" · ");
}

/** Badge text: never wider than "99+", so the nav never reflows. */
export function badgeText(unread: number): string {
  return unread > 99 ? "99+" : String(unread);
}

/** Notification titles/messages are plain text from the API; this caps length for list rows. */
export function clip(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, max - 1)}…`;
}

const BLOCKED: Record<string, string> = {
  emergency_stop: "emergency stop is on",
  cycle_already_running: "a cycle is running",
  already_completed: "already completed",
  already_attempted: "catch-up already tried",
  attempts_exhausted: "gave up after every attempt",
  retry_wait: "waiting before the next try",
  on_battery: "waiting for mains power",
  offline: "waiting for the internet",
  catchup_window_disabled: "catch-up window disabled",
  outside_catchup_window: "too late to catch up",
};

/** Why a missed slot can't be caught up, in words; unknown codes are shown as-is. */
export function blockedLabel(reason: string | null): string {
  if (!reason) return "can catch up";
  return BLOCKED[reason] ?? reason.replace(/_/g, " ");
}

/** "9 Dec 2:00 AM" (IST, 12-hour) from an ISO time the API computed. */
export function slotTime(iso: string): string {
  const ms = parseApiTime(iso);
  if (Number.isNaN(ms)) return iso;
  const p = istParts(ms);
  const month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
    "Dec"][p.month];
  return `${p.day} ${month} ${clock12(p)}`;
}

/** True while a recovery request is younger than the API's two-minute cooldown. */
export function recentlyRequested(requestedAt: string | null, now: number | null): boolean {
  if (!requestedAt || now === null) return false;
  const t = Date.parse(requestedAt);
  return !Number.isNaN(t) && now - t < 120_000;
}
