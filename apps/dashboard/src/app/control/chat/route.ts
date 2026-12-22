import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const AGENT = /^[a-z]{1,24}$/;
const REPO = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const MAX_TEXT = 20_000;

type Body = Record<string, unknown>;
type Forward = { path: string; payload: Body };

const isId = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v) && v > 0;

/** Map one validated chat action onto a fixed API path. */
function route(body: Body): Forward | null {
  const { action, id } = body;
  if (action === "cancel") return isId(id) ? { path: `/messages/${id}/cancel`, payload: {} } : null;
  if (action === "delete") {
    return isId(id) ? { path: `/conversations/${id}/delete`, payload: {} } : null;
  }
  if (action !== "ask") return null;
  const { text, conversation_id: conversation, agent, repository, keep_local: local,
    spoken, web } = body;
  if (typeof text !== "string" || text.length > MAX_TEXT) return null;
  if (conversation !== undefined && !isId(conversation)) return null;
  if (agent !== undefined && !(typeof agent === "string" && AGENT.test(agent))) return null;
  if (repository !== undefined && !(typeof repository === "string" && REPO.test(repository))) return null;
  if (local !== undefined && typeof local !== "boolean") return null;
  if (spoken !== undefined && typeof spoken !== "boolean") return null;
  if (web !== undefined && typeof web !== "boolean") return null;
  return { path: "/messages", payload: { text, conversation_id: conversation, agent, repository,
    keep_local: local === true, ...(spoken ? { spoken } : {}), ...(web ? { web } : {}) } };
}

async function forward(path: string, init: RequestInit = {}): Promise<Response> {
  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}/api/chat${path}`, {
      ...init, cache: "no-store",
      headers: { "Content-Type": "application/json", ...(token ? { "X-Nexus-Token": token } : {}) },
    });
    return Response.json(await response.json(), { status: response.status,
      headers: { "Cache-Control": "no-store" } });
  } catch {
    return Response.json({ error: "NEXUS is not reachable" }, { status: 502 });
  }
}

/** Conversations are private to the owner, so reading them is guarded like every action:
 *  same-origin only, and the API token is added here, never in the browser. */
export async function GET(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  const id = new URL(req.url).searchParams.get("id");
  if (id === null) return forward("/conversations");
  if (!/^[1-9]\d{0,14}$/.test(id)) {
    return Response.json({ error: "invalid conversation" }, { status: 400 });
  }
  return forward(`/conversations/${id}`);
}

export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return Response.json({ error: "invalid JSON" }, { status: 400 });
  }
  const target = typeof body === "object" && body !== null ? route(body as Body) : null;
  if (!target) return Response.json({ error: "invalid chat request" }, { status: 400 });
  return forward(target.path, { method: "POST", body: JSON.stringify(target.payload) });
}
