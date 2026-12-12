import { describe, expect, it } from "vitest";
import { checkLocalHost, checkSameOrigin, extraAllowedHosts } from "../src/lib/request-guard";

const h = (init: Record<string, string>) => new Headers(init);

describe("request guard", () => {
  it("allows same-origin browser requests and local tools", () => {
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "http://localhost:3000",
      "sec-fetch-site": "same-origin" })).ok).toBe(true);
    expect(checkSameOrigin(h({ host: "127.0.0.1:3000" })).ok).toBe(true);
    expect(checkSameOrigin(h({ host: "[::1]:3000", origin: "http://[::1]:3000" })).ok).toBe(true);
  });

  it("allows the dashboard behind a local proxy on another port", () => {
    // 2026-12-12: Acknowledge all failed at localhost:50954 (a preview proxy to :3000)
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "http://localhost:50954",
      "sec-fetch-site": "same-origin" })).ok).toBe(true);
    expect(checkSameOrigin(h({ host: "127.0.0.1:3000", origin: "http://127.0.0.1:50954",
      "sec-fetch-site": "same-origin" })).ok).toBe(true);
  });

  it("refuses other local ports and non-loopback pages that claim the same origin", () => {
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "http://localhost:8080",
      "sec-fetch-site": "same-site" })).ok).toBe(false);
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "http://localhost:8080" })).ok)
      .toBe(false);
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "https://evil.example",
      "sec-fetch-site": "same-origin" })).ok).toBe(false);
  });

  it("refuses other websites", () => {
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "https://evil.example",
      "sec-fetch-site": "cross-site" })).ok).toBe(false);
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "https://evil.example" })).ok)
      .toBe(false);
    expect(checkSameOrigin(h({ host: "localhost:3000", "sec-fetch-site": "same-site" })).ok)
      .toBe(false);
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "null" })).ok).toBe(false);
  });

  it("refuses DNS-rebinding hosts unless explicitly allowed", () => {
    const rebinding = h({ host: "evil.example:3000", origin: "http://evil.example:3000",
      "sec-fetch-site": "same-origin" });
    expect(checkSameOrigin(rebinding).ok).toBe(false);
    expect(checkLocalHost(h({ host: "evil.example:3000" })).ok).toBe(false);
    expect(checkLocalHost(h({ host: "nexus.lan:3000" }), ["nexus.lan"]).ok).toBe(true);
  });

  it("reads extra hosts from the environment, trimmed", () => {
    const before = process.env.NEXUS_DASHBOARD_HOSTS;
    process.env.NEXUS_DASHBOARD_HOSTS = " pc.tail1234.ts.net , ,other.lan ";
    try {
      expect(extraAllowedHosts()).toEqual(["pc.tail1234.ts.net", "other.lan"]);
      expect(checkSameOrigin(h({ host: "pc.tail1234.ts.net", origin: "https://pc.tail1234.ts.net",
        "sec-fetch-site": "same-origin" }), extraAllowedHosts()).ok).toBe(true);
    } finally {
      if (before === undefined) delete process.env.NEXUS_DASHBOARD_HOSTS;
      else process.env.NEXUS_DASHBOARD_HOSTS = before;
    }
  });
});
