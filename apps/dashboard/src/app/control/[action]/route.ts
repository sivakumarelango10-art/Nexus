import { forwardPost } from "@/lib/forward";
import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { MAX_RESUME_REASON, validateResumeReason } from "@/lib/resume-control";
import { proxyToken } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const ALLOWED_RESUME_KEYS = new Set(["reason", "confirm"]);

export async function POST(req: Request, ctx: { params: Promise<{ action: string }> }) {
  const guard = checkSameOrigin(req.headers, extraAllowedHosts());
  if (!guard.ok) return Response.json({ error: guard.reason }, { status: guard.status });
  const { action } = await ctx.params;
  if (action !== "stop" && action !== "resume") {
    return Response.json({ error: "unknown action" }, { status: 404 });
  }
  const pToken = proxyToken();
  let payload: { reason: string; confirm: true } | undefined;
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
    payload = { reason: checked.reason, confirm: true };
  }

  return forwardPost(`/api/control/${action}`, payload,
    pToken ? { "X-Nexus-Proxy-Token": pToken } : {});
}
