import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { GET, POST } from "../src/app/control/chat/route";
import { answeredBy, parseMessage, readChat, webSources, type ChatMessageRow } from "../src/lib/chat";

const BASE = "http://127.0.0.1:3000/control/chat";
const SAME = { host: "127.0.0.1:3000", origin: "http://127.0.0.1:3000",
  "sec-fetch-site": "same-origin" };
const calls: { url: string; init: RequestInit }[] = [];

beforeEach(() => {
  calls.length = 0;
  vi.stubEnv("NEXUS_API_TOKEN", "test-token");
  vi.stubEnv("NEXUS_API_URL", "http://127.0.0.1:9");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit) => {
    calls.push({ url: input, init });
    return Response.json({ ok: true });
  }));
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const post = (body: unknown, headers: Record<string, string> = SAME) =>
  POST(new Request(BASE, { method: "POST", headers, body: JSON.stringify(body) }));
const get = (query = "", headers: Record<string, string> = SAME) =>
  GET(new Request(BASE + query, { headers }));

describe("control/chat route", () => {
  it("adds the token on the server for reads and questions", async () => {
    expect((await get()).status).toBe(200);
    expect((await get("?id=7")).status).toBe(200);
    expect((await post({ action: "ask", text: "hello" })).status).toBe(200);
    expect(calls.map((c) => c.url.replace("http://127.0.0.1:9/api/chat", ""))).toEqual(
      ["/conversations", "/conversations/7", "/messages"]);
    for (const c of calls) {
      expect((c.init.headers as Record<string, string>)["X-Nexus-Token"]).toBe("test-token");
    }
  });

  it("refuses other websites, for reading as well", async () => {
    const evil = { ...SAME, origin: "http://evil.example", "sec-fetch-site": "cross-site" };
    expect((await get("", evil)).status).toBe(403);
    expect((await post({ action: "ask", text: "x" }, evil)).status).toBe(403);
    expect((await get("", { host: "evil.example" })).status).toBe(403);
    expect(calls).toHaveLength(0);
  });

  it("forwards only known actions with valid fields", async () => {
    const bad = [null, "x", {}, { action: "start", id: 1 }, { action: "cancel", id: "1/../2" },
      { action: "delete", id: -1 }, { action: "ask", text: 5 },
      { action: "ask", text: "x", agent: "../stop" },
      { action: "ask", text: "x", repository: "no-owner" },
      { action: "ask", text: "x", keep_local: "yes" }, { action: "ask", text: "x", web: 1 },
      { action: "ask", text: "x", conversation_id: 1.5 }];
    for (const body of bad) expect((await post(body)).status, JSON.stringify(body)).toBe(400);
    for (const id of ["0", "1/delete", "abc", "-1"]) {
      expect((await get(`?id=${encodeURIComponent(id)}`)).status).toBe(400);
    }
    expect(calls).toHaveLength(0);
  });

  it("passes the choice to search the web on", async () => {
    await post({ action: "ask", text: "hi", web: true });
    expect(JSON.parse(String(calls[0]?.init.body))).toEqual({ text: "hi", keep_local: false,
      web: true });
  });

  it("does not pass unknown fields on", async () => {
    await post({ action: "ask", text: "hi", status: "done", path: "/api/control/resume" });
    expect(JSON.parse(String(calls[0]?.init.body))).toEqual({ text: "hi", keep_local: false });
  });
});

describe("web sources", () => {
  it("only stored https addresses become links", () => {
    const hrefs = ["https://pypi.org/project/x/", "http://pypi.org/", "javascript:alert(1)",
      "//evil.example", "https:///x", "/repositories"];
    const sources = hrefs.map((href, i) => ({ kind: "web", label: "x", href, n: i + 1 }));
    const row = { sources: [...sources, { kind: "memory", label: "m", href: "https://a.b/" }] };
    expect(webSources(row as unknown as ChatMessageRow).map((s) => s.href)).toEqual([hrefs[0]]);
  });

  it("finds source numbers in text, not in code", () => {
    expect(parseMessage("Out [2]. `a[1]`")).toEqual([{ kind: "paragraph", inlines: [
      { kind: "text", text: "Out " }, { kind: "cite", text: "[2]", n: 2 },
      { kind: "text", text: ". " }, { kind: "code", text: "a[1]" }] }]);
  });
});

describe("reading conversations", () => {
  it("rejects when the body is cut off, instead of returning an empty stand-in", async () => {
    const cut = new ReadableStream({ start: (c) => c.error(new DOMException("x", "AbortError")) });
    vi.stubGlobal("fetch", vi.fn(async () => new Response(cut, { status: 200 })));
    await expect(readChat(null)).rejects.toThrow();
  });

  it("shows the API's own explanation when it refuses", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "no such conversation" },
      { status: 404 })));
    await expect(readChat(9)).rejects.toThrow("no such conversation");
  });
});

describe("message text", () => {
  it("keeps HTML, links and images as plain text", () => {
    const text = "<img src=x onerror=alert(1)> ![a](http://evil/x.png) [b](javascript:1)";
    expect(parseMessage(text)).toEqual([{ kind: "paragraph", inlines: [{ kind: "text", text }] }]);
  });

  it("reads paragraphs, lists, headings, code and emphasis", () => {
    const blocks = parseMessage("## Plan\nfirst `x` and **y**\n\n1. one\n2. two\n- dot\n```py\na = 1\n\n- b\n```\nend");
    expect(blocks.map((b) => b.kind)).toEqual(
      ["heading", "paragraph", "list", "list", "code", "paragraph"]);
    expect(blocks[1]).toEqual({ kind: "paragraph", inlines: [
      { kind: "text", text: "first " }, { kind: "code", text: "x" },
      { kind: "text", text: " and " }, { kind: "bold", text: "y" }] });
    expect(blocks[2]).toMatchObject({ ordered: true, items: [[{ text: "one" }], [{ text: "two" }]] });
    expect(blocks[4]).toEqual({ kind: "code", text: "a = 1\n\n- b" });
  });

  it("survives an unfinished code block and empty text", () => {
    expect(parseMessage("```\nabc")).toEqual([{ kind: "code", text: "abc" }]);
    expect(parseMessage("")).toEqual([]);
  });

  it("says where an answer was written", () => {
    const m = (model: ChatMessageRow["model"]) => answeredBy({ model } as ChatMessageRow);
    expect(m({ provider: "ollama", model: "qwen3:4b", latency_ms: 86_900 }))
      .toBe("Written on this PC (qwen3:4b, 87 s)");
    expect(m({ provider: "groq", model: "llama" })).toBe("Written by Groq (llama)");
    expect(m({ method: "facts" })).toContain("no AI model");
    expect(m({})).toBe("");
  });
});
