import { checkLocalHost, extraAllowedHosts } from "@/lib/request-guard";
import { backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const ALLOWED = /^(health|state|events|repositories(\/[\w.-]+\/[\w.-]+(\/(scans|findings))?)?|inventory\/summary|discovery\/runs|jobs|repairs|ideas|policy|ai\/status|audit\/verify|notifications(\/summary)?|cycles(\/recovery)?|contributions|autonomy(\/history|\/repositories\/[\w.-]+\/[\w.-]+)?|approvals|agents(\/goals\/\d{1,9})?|memory(\/stats)?|diagnostics|integrations|self-care)$/;

/** Same-origin, read-only proxy to the local NEXUS API (streams SSE). Writes go through
 *  /control/* only. */
export async function GET(request: Request, ctx: { params: Promise<{ path: string[] }> }) {
  const guard = checkLocalHost(request.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  const { path } = await ctx.params;
  const joined = path.join("/");
  if (!ALLOWED.test(joined)) return Response.json({ error: "not found" }, { status: 404 });
  const search = new URL(request.url).search;
  try {
    const upstream = await fetch(`${backendUrl()}/api/${joined}${search}`, {
      cache: "no-store", signal: request.signal,
      headers: { Accept: request.headers.get("accept") ?? "application/json" },
    });
    const headers = new Headers();
    headers.set("Content-Type", upstream.headers.get("content-type") ?? "application/json");
    headers.set("Cache-Control", "no-cache, no-store");
    if (joined === "events") headers.set("X-Accel-Buffering", "no");
    return new Response(upstream.body, { status: upstream.status, headers });
  } catch {
    if (request.signal.aborted) return new Response(null, { status: 499 });
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
