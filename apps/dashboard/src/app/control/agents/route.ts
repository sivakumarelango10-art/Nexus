import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const REPO = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const KINDS = new Set(["repo_review", "repair"]);

type Body = Record<string, unknown>;
type Forward = { path: string; payload: Body };

const isReason = (v: unknown): v is string => typeof v === "string" && v.length <= 500;

/** Map one validated dashboard action onto a fixed API path. */
function route(body: Body): Forward | null {
  const { action, reason } = body;
  if (!isReason(reason)) return null;
  if (action === "start") {
    if (typeof body.kind !== "string" || !KINDS.has(body.kind)) return null;
    if (typeof body.repository !== "string" || !REPO.test(body.repository)) return null;
    if (body.rescan !== undefined && typeof body.rescan !== "boolean") return null;
    return { path: "/api/agents/goals", payload: { kind: body.kind, repository: body.repository,
      rescan: body.rescan === true, reason } };
  }
  if (action === "cancel") {
    const { id } = body;
    if (typeof id !== "number" || !Number.isSafeInteger(id) || id <= 0) return null;
    return { path: `/api/agents/goals/${id}/cancel`, payload: { reason } };
  }
  return null;
}

/** Start or cancel agent goals from the dashboard: same-origin only, validated here and again
 *  by the API; the API token is added server-side. */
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
  if (!forward) return Response.json({ error: "invalid agents request" }, { status: 400 });
  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}${forward.path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(token ? { "X-Nexus-Token": token } : {}) },
      body: JSON.stringify(forward.payload),
      cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
