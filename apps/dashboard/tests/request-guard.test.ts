import { describe, expect, it } from "vitest";
import { checkLocalHost, checkSameOrigin } from "../src/lib/request-guard";

const h = (init: Record<string, string>) => new Headers(init);

describe("request guard", () => {
  it("allows same-origin browser requests and local tools", () => {
    expect(checkSameOrigin(h({ host: "localhost:3000", origin: "http://localhost:3000",
      "sec-fetch-site": "same-origin" })).ok).toBe(true);
    expect(checkSameOrigin(h({ host: "127.0.0.1:3000" })).ok).toBe(true);
    expect(checkSameOrigin(h({ host: "[::1]:3000", origin: "http://[::1]:3000" })).ok).toBe(true);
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
});
