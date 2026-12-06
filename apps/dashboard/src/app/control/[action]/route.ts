import { apiToken, backendUrl } from "@/lib/server-config";

export const dynamic = "force-dynamic";

export async function POST(_req: Request, ctx: { params: Promise<{ action: string }> }) {
  const { action } = await ctx.params;
  if (action !== "stop" && action !== "resume") {
    return Response.json({ error: "unknown action" }, { status: 404 });
  }
  const token = apiToken();
  try {
    const response = await fetch(`${backendUrl()}/api/control/${action}`, {
      method: "POST", headers: token ? { "X-Nexus-Token": token } : {}, cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
