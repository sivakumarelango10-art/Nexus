import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

/** Notification and missed-cycle recovery actions from the dashboard. Same-origin only; the body is validated here and
 *  again by the API; the API token is added server-side and never reaches the browser. */
export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return Response.json({ error: "invalid JSON" }, { status: 400 });
  }
  const action = (body as { action?: unknown })?.action;
  const id = (body as { id?: unknown })?.id;
  let path: string;
  if (action === "ack" && typeof id === "number" && Number.isSafeInteger(id) && id > 0) {
    path = `/api/notifications/${id}/ack`;
  } else if (action === "ack-all") {
    path = "/api/notifications/ack-all";
  } else if (action === "test") {
    path = "/api/notifications/test?severity=WARNING";
  } else if (action === "recover-cycle") {
    path = "/api/cycles/recover"; // the API re-checks every recovery safeguard
  } else {
    return Response.json({ error: "unknown action" }, { status: 400 });
  }

  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}${path}`, {
      method: "POST", headers: token ? { "X-Nexus-Token": token } : {}, cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
