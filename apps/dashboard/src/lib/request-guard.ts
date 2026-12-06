/** Request checks for the dashboard's server routes (no secrets here, so it is unit-testable).
 *
 * The dashboard server attaches the NEXUS API token to /control/* calls, so it must never act
 * for another website open in the same browser:
 *  - Host must be a loopback name, which defeats DNS rebinding (evil.example -> 127.0.0.1).
 *  - Cross-site or cross-origin browser requests are refused (Sec-Fetch-Site / Origin).
 * Requests with neither header (curl, scripts) come from local processes, which could read
 * the .env file anyway.
 */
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
    if (originHost !== (headers.get("host") ?? "").trim().toLowerCase()) {
      return { ok: false, status: 403, reason: "cross-origin request refused" };
    }
  }
  return { ok: true };
}

export function extraAllowedHosts(): string[] {
  return (process.env.NEXUS_DASHBOARD_HOSTS ?? "").split(",").filter(Boolean);
}
