import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const STATUSES = new Set(["false_positive", "accepted_risk", "open"]);

/** Finding triage from the dashboard: same-origin only, validated here and again by the API; the
 *  API token is added server-side and never reaches the browser. */
export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return Response.json({ error: "invalid JSON" }, { status: 400 });
  }
  const { id, status, reason } = (body ?? {}) as { id?: unknown; status?: unknown; reason?: unknown };
  if (typeof id !== "number" || !Number.isSafeInteger(id) || id <= 0
    || typeof status !== "string" || !STATUSES.has(status)
    || (reason !== undefined && (typeof reason !== "string" || reason.length > 500))) {
    return Response.json({ error: "invalid triage request" }, { status: 400 });
  }

  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}/api/findings/${id}/triage`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(token ? { "X-Nexus-Token": token } : {}) },
      body: JSON.stringify({ status, reason: reason ?? "" }),
      cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
