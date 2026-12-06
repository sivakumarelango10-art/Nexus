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
