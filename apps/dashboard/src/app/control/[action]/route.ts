import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { MAX_RESUME_REASON, validateResumeReason } from "@/lib/resume-control";
import { apiToken, backendUrl, proxyToken } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const ALLOWED_RESUME_KEYS = new Set(["reason", "confirm"]);

async function parseUpstreamJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch {
    return { error: text.slice(0, 300) || `HTTP ${response.status}` };
  }
}

export async function POST(req: Request, ctx: { params: Promise<{ action: string }> }) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  const { action } = await ctx.params;
  if (action !== "stop" && action !== "resume") {
    return Response.json({ error: "unknown action" }, { status: 404 });
  }
  const token = apiToken();
  const pToken = proxyToken();
  const headers: Record<string, string> = {
    ...(token ? { "X-Nexus-Token": token } : {}),
    ...(pToken ? { "X-Nexus-Proxy-Token": pToken } : {}),
  };

  let body: string | undefined;
  if (action === "resume") {
    let parsed: unknown;
    try {
      parsed = await req.json();
    } catch {
      return Response.json(
        { error: "resume requires a JSON object containing reason and confirm: true" },
        { status: 400 },
      );
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      return Response.json(
        { error: "resume requires a JSON object containing reason and confirm: true" },
        { status: 400 },
      );
    }
    const record = parsed as Record<string, unknown>;
    const unexpected = Object.keys(record).filter((k) => !ALLOWED_RESUME_KEYS.has(k));
    if (unexpected.length > 0) {
      return Response.json(
        { error: `unexpected fields in resume request: ${unexpected.sort().join(", ")}` },
        { status: 400 },
      );
    }
    if (record.confirm !== true) {
      return Response.json(
        { error: "explicit confirmation (confirm: true) is required to resume NEXUS" },
        { status: 400 },
      );
    }
    const checked = validateResumeReason(record.reason, MAX_RESUME_REASON);
    if (!checked.ok) {
      return Response.json({ error: checked.error }, { status: 400 });
    }
    headers["Content-Type"] = "application/json";
    body = JSON.stringify({ reason: checked.reason, confirm: true });
  }

  try {
    const response = await fetch(`${backendUrl()}/api/control/${action}`, {
      method: "POST",
      headers,
      body,
      cache: "no-store",
    });
    return Response.json(await parseUpstreamJson(response), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
