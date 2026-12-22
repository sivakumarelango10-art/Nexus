import { apiToken, backendUrl } from "./server-config";

/** The API's answer as JSON. A crash page or empty body becomes `{ error }`, so the browser can
 *  say what happened instead of "backend unreachable". */
export async function parseUpstream(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return response.ok ? {} : { error: `NEXUS API answered HTTP ${response.status}` };
  try {
    return JSON.parse(text);
  } catch {
    return { error: text.slice(0, 300) };
  }
}

/** POST to a fixed API path with the token added on the server. The caller has already checked
 *  the origin and the body. */
export async function forwardPost(path: string, payload?: unknown,
  extraHeaders: Record<string, string> = {}): Promise<Response> {
  const token = apiToken();
  const headers: Record<string, string> = { ...extraHeaders,
    ...(token ? { "X-Nexus-Token": token } : {}),
    ...(payload === undefined ? {} : { "Content-Type": "application/json" }) };
  try {
    const response = await fetch(`${backendUrl()}${path}`, { method: "POST", headers,
      body: payload === undefined ? undefined : JSON.stringify(payload), cache: "no-store" });
    return Response.json(await parseUpstream(response), { status: response.status });
  } catch {
    return Response.json({ error: "backend unreachable" }, { status: 502 });
  }
}
