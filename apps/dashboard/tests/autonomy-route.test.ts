import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { POST } from "../src/app/control/autonomy/route";

const ORIG_FETCH = globalThis.fetch;
const ORIG_TOKEN = process.env.NEXUS_API_TOKEN;

function req(body: unknown): Request {
  return new Request("http://127.0.0.1:3000/control/autonomy", {
    method: "POST",
    headers: {
      host: "127.0.0.1:3000",
      origin: "http://127.0.0.1:3000",
      "sec-fetch-site": "same-origin",
      "content-type": "application/json",
    },
    body: JSON.stringify(body),
  });
}

afterEach(() => {
  globalThis.fetch = ORIG_FETCH;
  if (ORIG_TOKEN === undefined) delete process.env.NEXUS_API_TOKEN;
  else process.env.NEXUS_API_TOKEN = ORIG_TOKEN;
  vi.restoreAllMocks();
});

describe("control/autonomy route: asking again", () => {
  it("maps an expired approval onto its renew path and refuses anything but an id", async () => {
    process.env.NEXUS_API_TOKEN = "test-token";
    const seen: string[] = [];
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => {
      seen.push(String(url));
      return Response.json({ approval: { id: 5 } });
    }) as typeof fetch;
    expect((await POST(req({ action: "renew", id: 4, reason: "Asked again" }))).status).toBe(200);
    expect(seen).toHaveLength(1);
    expect(seen[0]).toMatch(/\/api\/approvals\/4\/renew$/);
    for (const id of ["4", "../4", 0, -1, 1.5, null]) {
      expect((await POST(req({ action: "renew", id, reason: "Asked again" }))).status).toBe(400);
    }
    expect(seen).toHaveLength(1);
  });
});

describe("control/autonomy route (UI-001 branch_push allowlist)", () => {
  it("allows saving global branch_push operation overrides", async () => {
    process.env.NEXUS_API_TOKEN = "test-token";
    const calls: Array<{ url: string; body: unknown }> = [];
    globalThis.fetch = vi.fn(async (input, init) => {
      calls.push({ url: String(input), body: JSON.parse(String(init?.body ?? "{}")) });
      return Response.json({ ok: true });
    }) as typeof fetch;

    for (const perm of ["deny", "approval", "inherit", "allow"]) {
      const res = await POST(
        req({
          action: "global",
          reason: "configure branch push policy",
          operations: { branch_push: perm },
        }),
      );
      expect(res.status).toBe(200);
    }

    expect(calls).toHaveLength(4);
    expect(calls.every((c) => c.url.endsWith("/api/autonomy/global"))).toBe(true);
    expect(calls.map((c) => (c.body as { operations: { branch_push: string } }).operations.branch_push))
      .toEqual(["deny", "approval", "inherit", "allow"]);
  });

  it("allows saving repository branch_push policy overrides", async () => {
    process.env.NEXUS_API_TOKEN = "test-token";
    const fetchMock = vi.fn(async () => Response.json({ ok: true })) as typeof fetch;
    globalThis.fetch = fetchMock;

    const res = await POST(
      req({
        action: "repo",
        repo: "sivakumarelango10-art/storeside",
        reason: "require approval for branch pushes",
        fields: { mode: 3, operations: { branch_push: "approval" } },
      }),
    );

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = (fetchMock as unknown as ReturnType<typeof vi.fn>).mock.calls[0] as [
      string,
      RequestInit,
    ];
    expect(url).toMatch(/\/api\/autonomy\/repositories\/sivakumarelango10-art\/storeside$/);
    expect(JSON.parse(String(init.body))).toEqual({
      mode: 3,
      operations: { branch_push: "approval" },
      reason: "require approval for branch pushes",
    });
  });

  it("still rejects unknown operations and invalid permissions before calling backend", async () => {
    const fetchMock = vi.fn() as typeof fetch;
    globalThis.fetch = fetchMock;

    const badOp = await POST(
      req({
        action: "global",
        reason: "invalid op test",
        operations: { force_push: "allow" },
      }),
    );
    expect(badOp.status).toBe(400);

    const badPerm = await POST(
      req({
        action: "repo",
        repo: "sivakumarelango10-art/storeside",
        reason: "invalid perm test",
        fields: { operations: { branch_push: "auto" } },
      }),
    );
    expect(badPerm.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
