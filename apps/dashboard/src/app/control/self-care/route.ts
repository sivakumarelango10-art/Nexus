import { forwardPost } from "@/lib/forward";
import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";

export const dynamic = "force-dynamic";

const SHA = /^[0-9a-f]{40}$/;
type Body = Record<string, unknown>;

/** Map one validated dashboard action onto a fixed API path. */
function route(body: Body): { path: string; payload?: Body } | null {
  const { action, id, sha, reason } = body;
  if (action === "check") return { path: "/api/self-care/check" };
  if (action === "install") {
    if (typeof sha !== "string" || !SHA.test(sha) || body.confirm !== true) return null;
    return { path: "/api/self-care/updates", payload: { sha, confirm: true } };
  }
  if (typeof id !== "number" || !Number.isSafeInteger(id) || id <= 0) return null;
  if (action === "repair") return { path: `/api/self-care/problems/${id}/repair` };
  if (action === "dismiss") {
    if (typeof reason !== "string" || reason.trim().length < 5 || reason.length > 300) return null;
    return { path: `/api/self-care/problems/${id}/dismiss`, payload: { reason: reason.trim() } };
  }
  return null;
}

/** Update or repair NEXUS from the dashboard: same-origin only, validated here and again by the
 *  API; the API token is added server-side. */
export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return Response.json({ error: "invalid JSON" }, { status: 400 });
  }
  const forward = typeof body === "object" && body !== null ? route(body as Body) : null;
  if (!forward) return Response.json({ error: "invalid request" }, { status: 400 });
  return forwardPost(forward.path, forward.payload);
}
