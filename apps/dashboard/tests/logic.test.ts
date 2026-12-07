import { describe, expect, it } from "vitest";
import { relativeTime } from "@/lib/api";
import { backoff } from "@/lib/live";
import { exitDuration, stagger } from "@/lib/motion";
import { DOWN_AFTER_MS, nextTier, UP_AFTER_MS, type TierState } from "@/lib/quality";
import { cameraFor, STATE_STATION, STATION_ROUTE, stationActivity, stationForRoute }
  from "@/lib/scene-map";
import type { NexusState } from "@/lib/types";
import { classifyRenderer } from "@/lib/webgl";

describe("quality hysteresis", () => {
  const start: TierState = { tier: "medium", belowSince: null, aboveSince: null };

  it("steps down only after 2 s over budget", () => {
    let s = nextTier(start, 30, 0);
    expect(s.tier).toBe("medium");
    s = nextTier(s, 30, DOWN_AFTER_MS - 1);
    expect(s.tier).toBe("medium");
    s = nextTier(s, 30, DOWN_AFTER_MS);
    expect(s.tier).toBe("low");
  });

  it("steps up only after 10 s comfortably under budget", () => {
    let s = nextTier(start, 8, 0);
    s = nextTier(s, 8, UP_AFTER_MS - 1);
    expect(s.tier).toBe("medium");
    s = nextTier(s, 8, UP_AFTER_MS);
    expect(s.tier).toBe("high");
  });

  it("a single good frame resets the downgrade timer (no flicker)", () => {
    let s = nextTier(start, 30, 0);
    s = nextTier(s, 15, 1000);
    s = nextTier(s, 30, 1500);
    s = nextTier(s, 30, 3000);
    expect(s.tier).toBe("medium");
  });

  it("never goes below low or above high", () => {
    expect(nextTier({ tier: "low", belowSince: 0, aboveSince: null }, 99, 1e6).tier).toBe("low");
    expect(nextTier({ tier: "high", belowSince: null, aboveSince: 0 }, 1, 1e6).tier).toBe("high");
  });
});

describe("motion tokens", () => {
  it("caps stagger at 8 items and makes exits 25% faster", () => {
    expect(stagger(3)).toBeCloseTo(0.09);
    expect(stagger(20)).toBeCloseTo(stagger(8));
    expect(exitDuration(0.28)).toBeCloseTo(0.21);
  });
});

describe("live connection", () => {
  it("backs off exponentially up to 30 s", () => {
    expect([0, 1, 2, 3].map(backoff)).toEqual([1000, 2000, 4000, 8000]);
    expect(backoff(20)).toBe(30_000);
  });

  it("formats relative times", () => {
    const now = Date.parse("2026-12-06T12:00:00Z");
    expect(relativeTime("2026-12-06T11:59:30", now)).toBe("30s ago");
    expect(relativeTime("2026-12-06T10:00:00+00:00", now)).toBe("2h ago");
    expect(relativeTime(null, now)).toBe("—");
    expect(relativeTime("garbage", now)).toBe("—");
  });
});

describe("scene mapping", () => {
  it("maps routes and agent states to workstations", () => {
    expect(stationForRoute("/")).toBe("core");
    expect(stationForRoute("/repositories")).toBe("scanner");
    expect(stationForRoute("/tasks/12")).toBe("forge");
    expect(stationForRoute("/unknown")).toBe("core");
    expect(STATE_STATION.repairing).toBe("forge");
    expect(STATE_STATION.stopped).toBe("vault");
    const cam = cameraFor("forge");
    expect(cam.position[1]).toBeGreaterThan(cam.target[1]);
  });

  it("sends software renderers to 2D unless forced", () => {
    expect(classifyRenderer("ANGLE (NVIDIA RTX A2000 Laptop GPU Direct3D11)").ok).toBe(true);
    expect(classifyRenderer("ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device))").ok).toBe(false);
    expect(classifyRenderer("SwiftShader", true).ok).toBe(true);
    expect(classifyRenderer("").ok).toBe(false);
  });
});

function liveState(over: Partial<NexusState> = {}): NexusState {
  return {
    version: "test", agent: { state: "idle", job: null, target: null, since: null }, stop: false,
    queue: {}, jobs: [], repairs: [], ideas: [],
    portfolio: { repositories: 43, scanned: 41, average_health: 80, by_category: {} },
    notifications: { unread: 3 } as NexusState["notifications"],
    autonomy: { mode: 5, mode_name: "full", default_mode: 5, pending_approvals: 0 },
    agents: { roles: [], active_goals: 0, running_tasks: 0, goals: [] },
    ...over,
  };
}

describe("station activity (motion only from real work)", () => {
  it("is at rest with no data and with an idle backend", () => {
    expect(Object.values(stationActivity(null)).every((a) => !a.active)).toBe(true);
    const idle = stationActivity(liveState());
    expect(Object.values(idle).some((a) => a.active)).toBe(false);
    expect(idle.scanner.detail).toBe("41/43 repositories scanned");
    expect(idle.vault.detail).toBe("3 unread alerts");
  });

  it("lights the station where real jobs run, scaled by count", () => {
    const jobs = [1, 2].map((id) => ({ id, kind: "scan", target: "r", status: "running",
      attempts: 1, error: "", updated_at: "" }));
    const a = stationActivity(liveState({ jobs }));
    expect(a.scanner.active).toBe(true);
    expect(a.scanner.detail).toBe("2 scans in progress");
    expect(a.scanner.level).toBeCloseTo(2 / 3);
    expect(a.forge.active).toBe(false);
  });

  it("flags approvals and the emergency stop for the operator", () => {
    const waiting = stationActivity(liveState({ autonomy: { mode: 5, mode_name: "full",
      default_mode: 5, pending_approvals: 2 } }));
    expect(waiting.review).toMatchObject({ active: true, alert: true,
      detail: "2 approvals waiting" });
    const stopped = stationActivity(liveState({ stop: true,
      agent: { state: "stopped", job: null, target: null, since: null } }));
    expect(stopped.vault).toMatchObject({ active: true, alert: true,
      detail: "emergency stop engaged" });
  });

  it("routes every station to a real view", () => {
    expect(Object.values(STATION_ROUTE).map((r) => r.href)).toEqual(
      ["/agents", "/repositories", "/tasks", "/autonomy", "/projects", "/security"]);
  });
});
