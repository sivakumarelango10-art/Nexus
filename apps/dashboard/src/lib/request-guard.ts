/** Request checks for the dashboard's server routes (no secrets here, so it is unit-testable).
 *
 * The dashboard server attaches the NEXUS API token to /control/* calls, so it must never act
 * for another website open in the same browser:
 *  - Host must be a loopback name, which defeats DNS rebinding (evil.example -> 127.0.0.1).
 *  - Cross-site or cross-origin browser requests are refused (Sec-Fetch-Site / Origin).
 * Requests with neither header (curl, scripts) come from local processes, which could read
 * the .env file anyway.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

export type GuardResult = { ok: true } | { ok: false; status: number; reason: string };

function hostname(host: string): string {
  const h = host.trim().toLowerCase();
  if (h.startsWith("[")) return h.slice(0, h.indexOf("]") + 1);
  return h.split(":")[0] ?? "";
}

export function checkLocalHost(headers: Headers, extraHosts: string[] = []): GuardResult {
  const host = headers.get("host");
  if (!host) return { ok: false, status: 400, reason: "missing Host" };
  const name = hostname(host);
  const allowed = LOOPBACK.has(name) || extraHosts.map((h) => h.trim().toLowerCase()).includes(name);
  return allowed ? { ok: true } : { ok: false, status: 403, reason: "host not allowed" };
}

export function checkSameOrigin(headers: Headers, extraHosts: string[] = []): GuardResult {
  const local = checkLocalHost(headers, extraHosts);
  if (!local.ok) return local;
  const site = headers.get("sec-fetch-site");
  if (site && site !== "same-origin" && site !== "none") {
    return { ok: false, status: 403, reason: "cross-site request refused" };
  }
  const origin = headers.get("origin");
  if (origin) {
    let originHost: string;
    try {
      originHost = new URL(origin).host.toLowerCase();
    } catch {
      return { ok: false, status: 403, reason: "bad Origin" };
    }
    const host = (headers.get("host") ?? "").trim().toLowerCase();
    // A local proxy in front of the dashboard (an IDE or app preview on another localhost
    // port) rewrites Host to :3000 but keeps the page's Origin. The browser's own
    // Sec-Fetch-Site (pages cannot set it) still says same-origin, and a page on any other
    // port gets "same-site", so only a loopback page behind such a proxy passes here.
    const proxied = site === "same-origin" && LOOPBACK.has(hostname(originHost));
    if (originHost !== host && !proxied) {
      return { ok: false, status: 403, reason: "cross-origin request refused" };
    }
  }
  return { ok: true };
}

/** Extra host names (e.g. the Tailscale name the dashboard is served on): the environment
 *  first, then NEXUS_DASHBOARD_HOSTS in the NEXUS root .env, as documented. */
export function extraAllowedHosts(): string[] {
  let raw = process.env.NEXUS_DASHBOARD_HOSTS;
  if (raw === undefined) {
    try {
      const text = readFileSync(join(process.cwd(), "..", "..", ".env"), "utf-8");
      const line = text.split(/\r?\n/).find((l) => l.startsWith("NEXUS_DASHBOARD_HOSTS="));
      raw = line?.slice("NEXUS_DASHBOARD_HOSTS=".length);
    } catch {
      raw = undefined;
    }
  }
  return (raw ?? "").split(",").map((h) => h.trim()).filter(Boolean);
}
