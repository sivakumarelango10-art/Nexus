import { describe, expect, it } from "vitest";
import {
  badgeText, blockedLabel, clip, deliveryLabel, recentlyRequested, slotTime, sortNotifications,
} from "@/lib/notifications";
import type { NotificationRow } from "@/lib/types";

function row(over: Partial<NotificationRow>): NotificationRow {
  return {
    id: 1, category: "test", severity: "INFO", title: "t", message: "", source: "nexus",
    repository: null, job_id: null, occurrences: 1, created_at: "2026-12-01T00:00:00",
    last_seen_at: "2026-12-01T00:00:00", acknowledged_at: null, deliveries: [], ...over,
  };
}

describe("notification helpers", () => {
  it("sorts unread first, then by severity, then newest", () => {
    const rows = [
      row({ id: 1, severity: "CRITICAL", acknowledged_at: "2026-12-01T01:00:00" }),
      row({ id: 2, severity: "WARNING", last_seen_at: "2026-12-01T05:00:00" }),
      row({ id: 3, severity: "ERROR", last_seen_at: "2026-12-01T01:00:00" }),
      row({ id: 4, severity: "WARNING", last_seen_at: "2026-12-01T06:00:00" }),
    ];
    expect(sortNotifications(rows).map((r) => r.id)).toEqual([3, 4, 2, 1]);
    expect(rows[0]?.id).toBe(1); // input not mutated
  });

  it("labels delivery status per channel", () => {
    expect(deliveryLabel(row({}))).toBe("dashboard only");
    expect(deliveryLabel(row({ deliveries: [
      { channel: "desktop", status: "sent", attempts: 1, last_error: null },
      { channel: "email", status: "failed", attempts: 5, last_error: "smtp" },
    ] }))).toBe("desktop sent · email failed ×5");
  });

  it("caps the badge so the nav never reflows", () => {
    expect(badgeText(0)).toBe("0");
    expect(badgeText(99)).toBe("99");
    expect(badgeText(100)).toBe("99+");
  });

  it("clips long text with an ellipsis", () => {
    expect(clip("abc", 5)).toBe("abc");
    expect(clip("abcdef", 4)).toBe("abc…");
  });

  it("describes recovery blocks and slot times without the browser timezone", () => {
    expect(blockedLabel(null)).toBe("can catch up");
    expect(blockedLabel("outside_catchup_window")).toBe("too late to catch up");
    expect(blockedLabel("new_reason_code")).toBe("new reason code");
    expect(slotTime("2026-12-06T02:00:00+05:30")).toBe("6 Dec 2:00 AM");
    expect(slotTime("2026-12-06T20:00:00+05:30")).toBe("6 Dec 8:00 PM");
    expect(slotTime("2026-12-05T20:30:00Z")).toBe("6 Dec 2:00 AM"); // UTC in, IST out
  });

  it("holds the recovery button only during the two-minute cooldown", () => {
    const at = "2026-12-06T10:00:00+00:00";
    const t = Date.parse(at);
    expect(recentlyRequested(null, t)).toBe(false);
    expect(recentlyRequested(at, null)).toBe(false);
    expect(recentlyRequested(at, t + 119_000)).toBe(true);
    expect(recentlyRequested(at, t + 121_000)).toBe(false);
  });
});
