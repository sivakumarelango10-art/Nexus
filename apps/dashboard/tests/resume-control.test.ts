import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { POST } from "../src/app/control/[action]/route";
import { executeResumeFlow, validateResumeReason } from "../src/lib/resume-control";

const ORIG_FETCH = globalThis.fetch;
const ORIG_API_TOKEN = process.env.NEXUS_API_TOKEN;
const ORIG_PROXY_TOKEN = process.env.NEXUS_DASHBOARD_PROXY_TOKEN;

function makeReq(action: string, body?: unknown, rawBody?: string): Request {
  const init: RequestInit = {
    method: "POST",
    headers: {
      host: "127.0.0.1:3000",
      origin: "http://127.0.0.1:3000",
      "sec-fetch-site": "same-origin",
      "content-type": "application/json",
    },
  };
  if (rawBody !== undefined) init.body = rawBody;
  else if (body !== undefined) init.body = JSON.stringify(body);
  return new Request(`http://127.0.0.1:3000/control/${action}`, init);
}

afterEach(() => {
  globalThis.fetch = ORIG_FETCH;
  if (ORIG_API_TOKEN === undefined) delete process.env.NEXUS_API_TOKEN;
  else process.env.NEXUS_API_TOKEN = ORIG_API_TOKEN;
  if (ORIG_PROXY_TOKEN === undefined) delete process.env.NEXUS_DASHBOARD_PROXY_TOKEN;
  else process.env.NEXUS_DASHBOARD_PROXY_TOKEN = ORIG_PROXY_TOKEN;
  vi.restoreAllMocks();
});

describe("control/[action] proxy route resume security", () => {
  it("rejects missing, empty, whitespace, oversized, or unconfirmed resume requests", async () => {
    const fetchMock = vi.fn() as typeof fetch;
    globalThis.fetch = fetchMock;

    const badPayloads: unknown[] = [
      undefined,
      {},
      { reason: "valid reason" },
      { reason: "valid reason", confirm: false },
      { reason: "valid reason", confirm: "true" },
      { reason: "", confirm: true },
      { reason: "   \t\n  ", confirm: true },
      { reason: "x".repeat(501), confirm: true },
      { reason: "valid", confirm: true, actor: "admin" },
      { reason: "valid", confirm: true, source: "spoofed" },
    ];

    for (const payload of badPayloads) {
      const res = await POST(makeReq("resume", payload), {
        params: Promise.resolve({ action: "resume" }),
      });
      expect(res.status).toBe(400);
    }

    const badJson = await POST(makeReq("resume", undefined, "{broken"), {
      params: Promise.resolve({ action: "resume" }),
    });
    expect(badJson.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("forwards confirmed resume with trimmed reason and server-side tokens only", async () => {
    process.env.NEXUS_API_TOKEN = "api-secret";
    process.env.NEXUS_DASHBOARD_PROXY_TOKEN = "proxy-secret";
    const fetchMock = vi.fn(async () =>
      Response.json({ stop: false, previous_stop: true, status: "resumed" }),
    ) as typeof fetch;
    globalThis.fetch = fetchMock;

    const res = await POST(
      makeReq("resume", { reason: "  verified safe state  ", confirm: true }),
      { params: Promise.resolve({ action: "resume" }) },
    );
    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = (fetchMock as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [
      string,
      RequestInit,
    ];
    expect(url).toMatch(/\/api\/control\/resume$/);
    expect(JSON.parse(String(init.body))).toEqual({
      reason: "verified safe state",
      confirm: true,
    });
    const headers = init.headers as Record<string, string>;
    expect(headers["X-Nexus-Token"]).toBe("api-secret");
    expect(headers["X-Nexus-Proxy-Token"]).toBe("proxy-secret");
    const responseText = await res.text();
    expect(responseText).not.toContain("api-secret");
    expect(responseText).not.toContain("proxy-secret");
  });

  it("surfaces non-JSON backend 500 responses without misreporting backend unreachable", async () => {
    const fetchMock = vi.fn(
      async () => new Response("Internal Server Error", { status: 500 }),
    ) as typeof fetch;
    globalThis.fetch = fetchMock;

    const res = await POST(
      makeReq("resume", { reason: "valid reason", confirm: true }),
      { params: Promise.resolve({ action: "resume" }) },
    );
    expect(res.status).toBe(500);
    const data = (await res.json()) as { error: string };
    expect(data.error).toContain("Internal Server Error");
  });

  it("keeps emergency stop working and rejects cross-site requests", async () => {
    const fetchMock = vi.fn(async () => Response.json({ stop: true })) as typeof fetch;
    globalThis.fetch = fetchMock;

    const okStop = await POST(makeReq("stop"), {
      params: Promise.resolve({ action: "stop" }),
    });
    expect(okStop.status).toBe(200);

    const crossSite = new Request("http://127.0.0.1:3000/control/resume", {
      method: "POST",
      headers: {
        host: "127.0.0.1:3000",
        origin: "https://evil.example",
        "sec-fetch-site": "cross-site",
        "content-type": "application/json",
      },
      body: JSON.stringify({ reason: "evil", confirm: true }),
    });
    const blocked = await POST(crossSite, { params: Promise.resolve({ action: "resume" }) });
    expect(blocked.status).toBe(403);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("resume-control flow helper", () => {
  it("blocks empty, whitespace, or unconfirmed submissions without calling API", async () => {
    expect(validateResumeReason("").ok).toBe(false);
    expect(validateResumeReason("   \t ").ok).toBe(false);
    expect(validateResumeReason("a".repeat(501)).ok).toBe(false);
    expect(validateResumeReason("  ok  ")).toEqual({ ok: true, reason: "ok" });

    const submitResume = vi.fn();
    const fetchActualStop = vi.fn();
    const noReason = await executeResumeFlow({
      reason: "   ",
      confirm: true,
      submitResume,
      fetchActualStop,
    });
    expect(noReason.ok).toBe(false);
    expect(noReason.status).toBe("blocked");

    const noConfirm = await executeResumeFlow({
      reason: "valid",
      confirm: false,
      submitResume,
      fetchActualStop,
    });
    expect(noConfirm.ok).toBe(false);
    expect(submitResume).not.toHaveBeenCalled();
    expect(fetchActualStop).not.toHaveBeenCalled();
  });

  it("toggles loading state, submits reason+confirm, and refreshes actual STOP state", async () => {
    const loadingStates: boolean[] = [];
    const submitResume = vi.fn(async () => ({ stop: false, status: "resumed" }));
    const fetchActualStop = vi.fn(async () => false);

    const res = await executeResumeFlow({
      reason: "  owner approved pilot  ",
      confirm: true,
      submitResume,
      fetchActualStop,
      onLoading: (v) => loadingStates.push(v),
    });

    expect(loadingStates).toEqual([true, false]);
    expect(submitResume).toHaveBeenCalledWith({
      reason: "owner approved pilot",
      confirm: true,
    });
    expect(fetchActualStop).toHaveBeenCalledTimes(1);
    expect(res.ok).toBe(true);
    expect(res.stop).toBe(false);
    expect(res.status).toBe("resumed");
  });

  it("never reports success on backend error, persistent STOP, or refresh failure", async () => {
    const loadingStates: boolean[] = [];
    const failReq = await executeResumeFlow({
      reason: "retry resume",
      confirm: true,
      submitResume: async () => { throw new Error("HTTP 400: missing confirmation"); },
      fetchActualStop: async () => true,
      onLoading: (v) => loadingStates.push(v),
    });
    expect(loadingStates).toEqual([true, false]);
    expect(failReq.ok).toBe(false);
    expect(failReq.stop).toBe(true);
    expect(failReq.message).toContain("STOP remains active");

    const stillStopped = await executeResumeFlow({
      reason: "verify real state",
      confirm: true,
      submitResume: async () => ({ stop: false, status: "resumed" }),
      fetchActualStop: async () => true,
    });
    expect(stillStopped.ok).toBe(false);
    expect(stillStopped.stop).toBe(true);
    expect(stillStopped.message).toContain("STOP is still active");

    const refreshFailed = await executeResumeFlow({
      reason: "refresh fails",
      confirm: true,
      submitResume: async () => ({ stop: false, status: "resumed" }),
      fetchActualStop: async () => { throw new Error("network down"); },
    });
    expect(refreshFailed.ok).toBe(false);
    expect(refreshFailed.stop).toBeNull();
  });
});
