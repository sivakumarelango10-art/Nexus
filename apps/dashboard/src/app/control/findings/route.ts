import { forwardPost } from "@/lib/forward";
import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";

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
  return forwardPost(`/api/findings/${id}/triage`, { status, reason: reason ?? "" });
}
