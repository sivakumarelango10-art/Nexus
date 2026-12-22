import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { POST } from "../src/app/control/self-care/route";
import { duration, headline, inProgress } from "../src/lib/self-care";
import type { SelfCare } from "../src/lib/types";

const ORIG_FETCH = globalThis.fetch;
const SHA = "b".repeat(40);

function req(body: unknown, origin = "http://127.0.0.1:3000"): Request {
  return new Request("http://127.0.0.1:3000/control/self-care", { method: "POST",
    headers: { host: "127.0.0.1:3000", origin, "content-type": "application/json" },
    body: JSON.stringify(body) });
}

afterEach(() => {
  globalThis.fetch = ORIG_FETCH;
  vi.unstubAllEnvs();
});

describe("control/self-care route", () => {
  it("sends each valid action to its fixed path with the token", async () => {
    vi.stubEnv("NEXUS_API_TOKEN", "test-token");
    const calls: [string, unknown, string | null][] = [];
    globalThis.fetch = vi.fn(async (url, init) => {
      calls.push([new URL(String(url)).pathname, init?.body ? JSON.parse(String(init.body)) : null,
        new Headers(init?.headers).get("x-nexus-token")]);
      return Response.json({ ok: true });
    }) as typeof fetch;
    for (const body of [{ action: "check" }, { action: "install", sha: SHA, confirm: true },
      { action: "repair", id: 3 }, { action: "dismiss", id: 3, reason: " a known one " }]) {
      expect((await POST(req(body))).status).toBe(200);
    }
    expect(calls).toEqual([
      ["/api/self-care/check", null, "test-token"],
      ["/api/self-care/updates", { sha: SHA, confirm: true }, "test-token"],
      ["/api/self-care/problems/3/repair", null, "test-token"],
      ["/api/self-care/problems/3/dismiss", { reason: "a known one" }, "test-token"]]);
  });

  it("refuses anything else without calling the API", async () => {
    const upstream = vi.fn();
    globalThis.fetch = upstream as typeof fetch;
    for (const body of [null, {}, { action: "install", sha: SHA }, { action: "repair" },
      { action: "install", sha: "main", confirm: true }, { action: "repair", id: "1/../2" },
      { action: "install", sha: SHA, confirm: "true" }, { action: "dismiss", id: 1, reason: "x" },
      { action: "dismiss", id: -1, reason: "long enough" }]) {
      expect((await POST(req(body))).status, JSON.stringify(body)).toBe(400);
    }
    expect((await POST(req({ action: "check" }, "https://evil.example"))).status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });
});

describe("self-care texts", () => {
  const update = { mode: "notify", repository: "o/Nexus", blockers: [], updates: [], check: null,
    installed: { sha: SHA, title: "x" } } as SelfCare["update"];
  const check = { reason: "", checked_at: "", latest: null, commits: [] };

  it("never claims to be current without a check", () => {
    expect(headline(update)).toMatch(/not looked/);
    expect(headline({ ...update, check: { ...check, state: "current" } })).toMatch(/newest version/);
    expect(headline({ ...update, check: { ...check, state: "blocked" } })).toMatch(/can't/);
    expect(headline({ ...update, installed: { sha: null } })).toMatch(/can't update itself/);
  });

  it("keeps looking only while something runs", () => {
    const row = { id: 1, from_sha: SHA, to_sha: SHA, error: null, requested_by: "t", steps: [],
      created_at: "", finished_at: null };
    const care = (status: "switching" | "installed"): SelfCare => ({
      update: { ...update, updates: [{ ...row, status }] },
      repair: { mode: "notify", repository: "o/Nexus", blocked: null, problems: [] } });
    expect(inProgress(care("switching"))).toBe(true);
    expect(inProgress(care("installed"))).toBe(false);
  });

  it("writes durations", () => {
    expect([duration(undefined), duration(4.2), duration(125)]).toEqual(["", "4 s", "2 min 5 s"]);
  });
});
