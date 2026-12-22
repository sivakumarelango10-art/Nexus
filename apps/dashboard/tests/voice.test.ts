import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { GET, POST } from "../src/app/control/voice/route";
import { appendText, deviceVoice, languageName, microphoneProblem } from "../src/lib/voice";

const BASE = "http://127.0.0.1:3000/control/voice";
const SAME = { host: "127.0.0.1:3000", origin: "http://127.0.0.1:3000",
  "sec-fetch-site": "same-origin" };
const EVIL = { host: "127.0.0.1:3000", origin: "http://evil.example", "sec-fetch-site": "cross-site" };
const calls: { url: string; init: RequestInit }[] = [];

beforeEach(() => {
  calls.length = 0;
  vi.stubEnv("NEXUS_API_TOKEN", "test-token");
  vi.stubEnv("NEXUS_API_URL", "http://127.0.0.1:9");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit) => {
    calls.push({ url: input, init });
    return new Response("sound", { headers: { "content-type": "audio/mpeg", "x-secret": "1" } });
  }));
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const record = (query = "", headers: Record<string, string> = SAME, size = 10) =>
  POST(new Request(BASE + query, { method: "POST", body: new Uint8Array(size),
    headers: { ...headers, "content-type": "audio/webm" } }));
const say = (body: unknown, headers: Record<string, string> = SAME) =>
  POST(new Request(BASE, { method: "POST", body: JSON.stringify(body),
    headers: { ...headers, "content-type": "application/json" } }));

describe("voice route", () => {
  it("refuses other origins before anything is forwarded", async () => {
    expect((await GET(new Request(BASE, { headers: EVIL }))).status).toBe(403);
    expect((await record("", EVIL)).status).toBe(403);
    expect((await say({ action: "speak", message_id: 1 }, EVIL)).status).toBe(403);
    expect(calls).toEqual([]);
  });

  it("forwards a recording with its context and adds the token on the server", async () => {
    expect((await record("?conversation=7&repository=me/atlas-web")).status).toBe(200);
    expect(calls[0]?.url).toBe(
      "http://127.0.0.1:9/api/voice/transcribe?conversation_id=7&repository=me%2Fatlas-web");
    expect(calls[0]?.init.headers).toMatchObject({ "X-Nexus-Token": "test-token" });
  });

  it("returns the sound and no other header from the API", async () => {
    const response = await say({ action: "speak", message_id: 3, part: 1 });
    expect(await response.text()).toBe("sound");
    expect(response.headers.get("content-type")).toBe("audio/mpeg");
    expect(response.headers.get("x-secret")).toBeNull();
    expect(calls[0]?.init.body).toBe('{"message_id":3,"part":1}');
  });

  it("accepts an answer's id only, never text to speak", async () => {
    for (const body of [{ action: "speak", text: "hello" }, { action: "speak", message_id: "1" },
      { action: "speak", message_id: 1.5 }, { action: "speak", message_id: 1, part: -1 },
      { action: "other", message_id: 1 }, null, 4]) {
      expect((await say(body)).status).toBe(400);
    }
    expect((await record("?conversation=1%3B2")).status).toBe(400);
    expect((await record("?repository=../../etc")).status).toBe(400);
    expect((await record("", SAME, 3_000_001)).status).toBe(413);
    expect(calls).toEqual([]);
  });
});

describe("the voice on this PC", () => {
  const voice = (lang: string, localService: boolean, isDefault = false) =>
    ({ lang, localService, default: isDefault });

  it("is never an online voice, even when there is no other", () => {
    expect(deviceVoice([voice("en-IN", false), voice("ta-IN", false)], "en-IN")).toBeNull();
    const local = voice("en-US", true);
    expect(deviceVoice([voice("en-IN", false), local], "en-IN")).toBe(local);
  });

  it("matches the language, best region first", () => {
    const [us, india, odia] = [voice("en-US", true, true), voice("en_IN", true), voice("or-IN", true)];
    expect(deviceVoice([us, india], "en-IN")).toBe(india);
    expect(deviceVoice([us, india], "ta-IN")).toBeNull();
    expect(deviceVoice([odia], "od-IN")).toBe(odia);
  });
});

describe("words around the microphone", () => {
  it("adds dictated words to a draft", () => {
    expect(appendText("", "hello")).toBe("hello");
    expect(appendText("Please ", "hello")).toBe("Please hello");
  });
  it("says what to do when it cannot start", () => {
    expect(microphoneProblem(new DOMException("x", "NotAllowedError"))).toContain("address bar");
    expect(microphoneProblem(new DOMException("x", "NotFoundError"))).toContain("No microphone");
    expect(microphoneProblem("odd")).toContain("Try again");
  });
  it("names languages", () => {
    expect(languageName("ta-IN")).toBe("Tamil");
    expect(languageName("od-IN")).toBe("Odia");
  });
});
