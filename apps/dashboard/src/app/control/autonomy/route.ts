import { checkSameOrigin, extraAllowedHosts } from "@/lib/request-guard";
import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

const REPO = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const OPS = new Set([
  "scan", "ai_analysis", "propose_patch", "branch_push", "open_pr", "merge", "create_repo",
]);
const PERMS = new Set(["deny", "approval", "inherit", "allow"]);
const CATEGORIES = new Set(["build", "type", "lint", "security", "test", "dependency", "secret",
  "environment"]);
const FIELDS = new Set(["mode", "operations", "repair_categories", "max_risk", "max_files",
  "max_lines", "max_prs_per_day", "rollback", "note"]);

type Body = Record<string, unknown>;
type Forward = { path: string; payload: Body };

const isMode = (v: unknown) => typeof v === "number" && Number.isInteger(v) && v >= 1 && v <= 5;
const isReason = (v: unknown) => typeof v === "string" && v.length <= 500;
const isCount = (v: unknown) => v === null || (typeof v === "number" && Number.isInteger(v)
  && v >= 0 && v <= 300);

function validOps(v: unknown): v is Record<string, string> {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return false;
  return Object.entries(v).every(([op, perm]) => OPS.has(op) && typeof perm === "string"
    && PERMS.has(perm));
}

function validFields(v: unknown): v is Body {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return false;
  for (const [key, value] of Object.entries(v)) {
    if (!FIELDS.has(key)) return false;
    if (key === "mode" && value !== null && !isMode(value)) return false;
    if (key === "operations" && !validOps(value)) return false;
    if (key === "repair_categories" && value !== null && !(Array.isArray(value)
      && value.every((c) => typeof c === "string" && CATEGORIES.has(c)))) return false;
    if (key === "max_risk" && value !== null && value !== "low" && value !== "medium") return false;
    if (["max_files", "max_lines", "max_prs_per_day"].includes(key) && !isCount(value)) return false;
    if (key === "rollback" && value !== null && value !== "delete_branch"
      && value !== "keep_branch") return false;
    if (key === "note" && value !== null && !(typeof value === "string" && value.length <= 300)) {
      return false;
    }
  }
  return true;
}

/** Map one validated dashboard action onto a fixed API path. Nothing from the request chooses
 *  the path except a repository name or approval id that passed the checks above. */
function route(body: Body): Forward | null {
  const { action, reason } = body;
  if (!isReason(reason)) return null;
  if (action === "global") {
    const payload: Body = { reason };
    if (body.mode !== undefined) { if (!isMode(body.mode)) return null; payload.mode = body.mode; }
    if (body.default_mode !== undefined) {
      if (!isMode(body.default_mode)) return null;
      payload.default_mode = body.default_mode;
    }
    if (body.operations !== undefined) {
      if (!validOps(body.operations)) return null;
      payload.operations = body.operations;
    }
    return { path: "/api/autonomy/global", payload };
  }
  if (action === "repo" || action === "reset") {
    if (typeof body.repo !== "string" || !REPO.test(body.repo)) return null;
    if (action === "reset") return { path: `/api/autonomy/repositories/${body.repo}/reset`,
      payload: { reason } };
    if (!validFields(body.fields)) return null;
    return { path: `/api/autonomy/repositories/${body.repo}`, payload: { ...body.fields, reason } };
  }
  if (action === "kill") return { path: "/api/autonomy/kill", payload: { reason } };
  if (action === "decide") {
    const { id, decision } = body;
    if (typeof id !== "number" || !Number.isSafeInteger(id) || id <= 0
      || (decision !== "approve" && decision !== "reject")) return null;
    return { path: `/api/approvals/${id}/decide`, payload: { decision, reason } };
  }
  return null;
}

/** Autonomy settings, kill switch and approval decisions from the dashboard: same-origin only,
 *  validated here and again by the API; the API token is added server-side. */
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
  if (!forward) return Response.json({ error: "invalid autonomy request" }, { status: 400 });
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
