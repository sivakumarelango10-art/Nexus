import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const REPO = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const ID = /^[1-9]\d{0,14}$/;
const MAX_AUDIO = 3_000_000; // the same limit as the API

const fail = (error: string, status: number) => Response.json({ error }, { status });

async function forward(path: string, init: RequestInit = {}): Promise<Response> {
  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}/api/voice${path}`, { ...init, cache: "no-store",
      headers: { ...init.headers, ...(token ? { "X-Nexus-Token": token } : {}) } });
    return new Response(await response.arrayBuffer(), { status: response.status, headers: {
      "Content-Type": response.headers.get("content-type") ?? "application/json",
      "Cache-Control": "no-store" } });
  } catch {
    return fail("NEXUS is not reachable", 502);
  }
}

/** Is voice set up? Never says anything about the key itself. */
export async function GET(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  return guard.ok ? forward("/status") : fail(guard.reason, guard.status);
}

/** A recording (audio body) becomes text; a JSON body asks to read one stored answer aloud. The
 *  browser can only name an answer, so this never speaks arbitrary text. */
export async function POST(req: Request) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return fail(guard.reason, guard.status);
  const type = req.headers.get("content-type") ?? "";
  if (type.startsWith("audio/")) {
    if (Number(req.headers.get("content-length") ?? 0) > MAX_AUDIO) {
      return fail("the recording is too long", 413);
    }
    const params = new URL(req.url).searchParams;
    const conversation = params.get("conversation");
    const repository = params.get("repository");
    if ((conversation !== null && !ID.test(conversation))
      || (repository !== null && !REPO.test(repository))) return fail("invalid voice request", 400);
    const audio = await req.arrayBuffer();
    if (audio.byteLength > MAX_AUDIO) return fail("the recording is too long", 413);
    const query = new URLSearchParams({ ...(conversation ? { conversation_id: conversation } : {}),
      ...(repository ? { repository } : {}) });
    return forward(`/transcribe?${query}`, { method: "POST", body: audio,
      headers: { "Content-Type": "application/octet-stream" } });
  }
  let body: { action?: unknown; message_id?: unknown; part?: unknown } | null;
  try {
    body = await req.json();
  } catch {
    return fail("invalid JSON", 400);
  }
  const id = body?.message_id;
  const part = body?.part ?? 0;
  if (typeof id !== "number" || !ID.test(String(id)) || typeof part !== "number"
    || !Number.isInteger(part) || part < 0 || part > 1000
    || (body?.action !== "plan" && body?.action !== "speak")) return fail("invalid voice request", 400);
  return forward(body.action === "plan" ? "/speech/plan" : "/speech", { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message_id: id, part }) });
}
