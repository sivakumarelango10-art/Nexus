import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const REPO = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const PERSON_KINDS = new Set(["instruction", "decision"]);

type Body = Record<string, unknown>;
type Forward = { path: string; payload: Body };

const isText = (v: unknown, max: number): v is string =>
  typeof v === "string" && v.trim().length > 0 && v.length <= max;
const isId = (v: unknown): v is number =>
  typeof v === "number" && Number.isSafeInteger(v) && v > 0;

/** Map one validated dashboard action onto a fixed API path. */
function route(body: Body): Forward | null {
  const { action } = body;
  if (action === "add") {
    if (typeof body.kind !== "string" || !PERSON_KINDS.has(body.kind)) return null;
    if (!isText(body.content, 2000)) return null;
    if (body.repository !== undefined && (typeof body.repository !== "string"
      || !REPO.test(body.repository))) return null;
    return { path: "/api/memory", payload: { kind: body.kind, content: body.content,
      ...(body.repository ? { repository: body.repository } : {}) } };
  }
  if (action === "correct") {
    if (!isId(body.id) || !isText(body.content, 2000) || !isText(body.reason, 500)) return null;
    return { path: `/api/memory/${body.id}/correct`,
      payload: { content: body.content, reason: body.reason } };
  }
  if (action === "forget") {
    if (!isId(body.id) || !isText(body.reason, 500)) return null;
    return { path: `/api/memory/${body.id}/forget`, payload: { reason: body.reason } };
  }
  return null;
}

/** Add instructions, correct or forget memory from the dashboard: same-origin only, validated
 *  here and again by the API; the API token is added server-side. */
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
  if (!forward) return Response.json({ error: "invalid memory request" }, { status: 400 });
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
