import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { agentAction, integrationTest, triageFinding } from "@/lib/api";
import { LiveStore, STALE_AFTER_MS } from "@/lib/live";
import { forwardPost } from "@/lib/forward";

vi.mock("server-only", () => ({}));

const answer = (body: string, status: number) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status })));

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("control routes pass on what the API said", () => {
  it("keeps the status and text of an answer that is not JSON", async () => {
    answer("Internal Server Error", 500);
    const response = await forwardPost("/api/x", {});
    expect(response.status).toBe(500); // not "502 backend unreachable"
    expect(await response.json()).toEqual({ error: "Internal Server Error" });
  });
  it("names the status when the answer is empty", async () => {
    answer("", 503);
    expect(await (await forwardPost("/api/x")).json())
      .toEqual({ error: "NEXUS API answered HTTP 503" });
  });
  it("says unreachable only when there was no answer", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("refused"); }));
    const response = await forwardPost("/api/x");
    expect(response.status).toBe(502);
    expect(await response.json()).toEqual({ error: "backend unreachable" });
  });
});

describe("browser actions show the API's own reason", () => {
  it("uses detail, then error, then the status", async () => {
    answer(JSON.stringify({ detail: "finding is closed" }), 409);
    await expect(triageFinding(1, "open", "x")).rejects.toThrow("finding is closed");
    answer(JSON.stringify({ error: "backend unreachable" }), 502);
    await expect(integrationTest("github")).rejects.toThrow("backend unreachable");
    answer("<html>", 500);
    await expect(integrationTest("ai")).rejects.toThrow("ai test failed (HTTP 500)");
  });
  it("reads FastAPI's list form for invalid input", async () => {
    answer(JSON.stringify({ detail: [{ msg: "reason is too short" }, { msg: "bad kind" }] }), 422);
    await expect(agentAction({ action: "cancel", id: 1, reason: "" }))
      .rejects.toThrow("reason is too short; bad kind");
  });
});

describe("live updates", () => {
  let listeners: Record<string, (e: unknown) => void>;
  beforeEach(() => {
    vi.useFakeTimers();
    listeners = {};
    class FakeEventSource {
      static OPEN = 1;
      readyState = 1; // it claims to be open all the time, like a hung connection
      addEventListener(name: string, fn: (e: unknown) => void) { listeners[name] = fn; }
      close() {}
    }
    vi.stubGlobal("window", {});
    vi.stubGlobal("EventSource", FakeEventSource);
  });
  const start = () => {
    const store = new LiveStore();
    const stop = store.subscribe(() => {});
    listeners.state!({ data: "{}" });
    return { store, stop };
  };

  it("becomes stale when an open connection falls silent, and live again on a sign of life", () => {
    const { store, stop } = start();
    expect(store.getSnapshot().connection).toBe("live");
    vi.advanceTimersByTime(STALE_AFTER_MS + 6000);
    expect(store.getSnapshot().connection).toBe("stale");
    listeners.ping!({});
    expect(store.getSnapshot().connection).toBe("live");
    stop();
  });
  it("stays live while only pings arrive (nothing changed)", () => {
    const { store, stop } = start();
    for (let i = 0; i < 12; i += 1) {
      vi.advanceTimersByTime(10_000);
      listeners.ping!({});
    }
    expect(store.getSnapshot().connection).toBe("live");
    stop();
  });
});
