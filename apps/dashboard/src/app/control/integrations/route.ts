import { forwardPost } from "@/lib/forward";
import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";

export const dynamic = "force-dynamic";

const TARGETS = new Set(["github", "ai", "platform"]);

/** Integration connection tests. Same-origin only; the target is allowlisted here and again
 *  by the API; the API token is added server-side and never reaches the browser. */
export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return Response.json({ error: "invalid JSON" }, { status: 400 });
  }
  const target = (body as { target?: unknown })?.target;
  if (typeof target !== "string" || !TARGETS.has(target)) {
    return Response.json({ error: "unknown integration" }, { status: 400 });
  }
  return forwardPost(`/api/integrations/${target}/test`);
}
