import { parseApiTime, stamp } from "./time";
import type { IntegrationTarget, IntegrationTestResult } from "./types";

/** Same-origin: the dashboard server proxies /api/* to the local NEXUS API at runtime. */
export const API_BASE = "";

export class ApiError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
  }
}

export async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, { signal, cache: "no-store" });
  if (!response.ok) throw new ApiError(response.status, `${path} → HTTP ${response.status}`);
  return (await response.json()) as T;
}

/** Control actions go through the dashboard's own server route so the API token never
 *  reaches the browser. */
export async function control(
  action: "stop" | "resume",
  payload?: { reason: string; confirm: true },
): Promise<{ stop: boolean; status?: string; previous_stop?: boolean; reason?: string }> {
  const init: RequestInit = { method: "POST" };
  if (action === "resume") {
    if (!payload || payload.confirm !== true || !payload.reason.trim()) {
      throw new ApiError(400, "Resume requires a non-empty reason and explicit confirmation.");
    }
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify({ reason: payload.reason.trim(), confirm: true });
  }
  const response = await fetch(`/control/${action}`, init);
  const data = (await response.json().catch(() => ({}))) as {
    stop?: boolean; status?: string; previous_stop?: boolean; reason?: string;
    detail?: string; error?: string;
  };
  if (!response.ok) {
    throw new ApiError(response.status, data.detail ?? data.error ?? `control ${action} failed`);
  }
  return {
    stop: Boolean(data.stop),
    status: data.status,
    previous_stop: data.previous_stop,
    reason: data.reason,
  };
}

/** Read the authoritative backend STOP flag without assuming optimistic success. */
export async function fetchStopState(): Promise<boolean> {
  const policy = await getJson<{ stop: boolean }>("/api/policy");
  return Boolean(policy.stop);
}

export type NotificationAction =
  | { action: "ack"; id: number } | { action: "ack-all" } | { action: "test" }
  | { action: "recover-cycle" };

/** Notification management also goes through the dashboard server (token stays server-side). */
export async function notificationAction(body: NotificationAction): Promise<unknown> {
  const response = await fetch("/control/notifications", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!response.ok) {
    let reason = `HTTP ${response.status}`;
    try {
      const data = (await response.json()) as { error?: unknown; detail?: unknown };
      const text = data.error ?? data.detail;
      if (typeof text === "string" && text) reason = text;
    } catch { /* not JSON: keep the status */ }
    throw new ApiError(response.status, reason);
  }
  return response.json();
}

/** Real connection test for one integration (token added server-side, receipt audited). */
export async function integrationTest(target: IntegrationTarget): Promise<IntegrationTestResult> {
  const response = await fetch("/control/integrations", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target }),
  });
  if (!response.ok) throw new ApiError(response.status, `${target} test failed`);
  return (await response.json()) as IntegrationTestResult;
}

export type TriageStatus = "false_positive" | "accepted_risk" | "open";

export async function triageFinding(id: number, status: TriageStatus, reason: string): Promise<unknown> {
  const response = await fetch("/control/findings", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, status, reason }),
  });
  if (!response.ok) throw new ApiError(response.status, `triage ${status} failed`);
  return response.json();
}

export type AgentAction =
  | { action: "start"; kind: "repo_review" | "repair"; repository: string; reason: string;
      rescan?: boolean }
  | { action: "cancel"; id: number; reason: string };

/** Starting and cancelling agent goals goes through the dashboard server (token stays
 *  server-side), like the autonomy controls. */
export async function agentAction<T = unknown>(body: AgentAction): Promise<T> {
  const response = await fetch("/control/agents", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = (await response.json().catch(() => ({}))) as { detail?: string; error?: string };
  if (!response.ok) {
    throw new ApiError(response.status, data.detail ?? data.error ?? `${body.action} failed`);
  }
  return data as T;
}

export type MemoryAction =
  | { action: "add"; kind: "instruction" | "decision"; content: string; repository?: string }
  | { action: "correct"; id: number; content: string; reason: string }
  | { action: "forget"; id: number; reason: string };

/** Memory changes go through the dashboard server (token stays server-side). */
export async function memoryAction<T = unknown>(body: MemoryAction): Promise<T> {
  const response = await fetch("/control/memory", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = (await response.json().catch(() => ({}))) as { detail?: string; error?: string };
  if (!response.ok) {
    throw new ApiError(response.status, data.detail ?? data.error ?? `${body.action} failed`);
  }
  return data as T;
}

export type AutonomyAction =
  | { action: "global"; reason: string; mode?: number; default_mode?: number;
      operations?: Record<string, string> }
  | { action: "repo"; repo: string; reason: string; fields: Record<string, unknown> }
  | { action: "reset"; repo: string; reason: string }
  | { action: "kill"; reason: string }
  | { action: "decide"; id: number; decision: "approve" | "reject"; reason: string };

/** Autonomy changes and approval decisions go through the dashboard server (token stays
 *  server-side). Errors carry the API's message so the page can say why. */
export async function autonomyAction<T = unknown>(body: AutonomyAction): Promise<T> {
  const response = await fetch("/control/autonomy", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = (await response.json().catch(() => ({}))) as { detail?: string; error?: string };
  if (!response.ok) {
    throw new ApiError(response.status, data.detail ?? data.error ?? `${body.action} failed`);
  }
  return data as T;
}

export function relativeTime(iso: string | null, now = Date.now()): string {
  if (!iso) return "—";
  const t = Date.parse(iso.endsWith("Z") || iso.includes("+") ? iso : `${iso}Z`);
  if (Number.isNaN(t)) return "—";
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

/** An API time as a compact IST 12-hour stamp ("9:41 AM", "Yesterday 2:07 AM"). */
export function istStamp(iso: string | null | undefined, now = Date.now()): string {
  return stamp(parseApiTime(iso), now);
}
