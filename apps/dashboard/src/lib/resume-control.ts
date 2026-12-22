export const MAX_RESUME_REASON = 500;

export type ResumeValidation =
  | { ok: true; reason: string }
  | { ok: false; error: string };

export function validateResumeReason(
  raw: unknown,
  maxLength: number = MAX_RESUME_REASON,
): ResumeValidation {
  if (typeof raw !== "string") {
    return { ok: false, error: "A non-empty reason is required to resume NEXUS." };
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: false, error: "A non-empty reason is required to resume NEXUS." };
  }
  if (trimmed.length > maxLength) {
    return { ok: false, error: `Reason must be at most ${maxLength} characters.` };
  }
  return { ok: true, reason: trimmed };
}

export interface ResumeFlowResult {
  ok: boolean;
  stop: boolean | null;
  status: "resumed" | "already_resumed" | "blocked" | "error";
  message: string;
}

export interface ResumeFlowDeps {
  reason: string;
  confirm: boolean;
  submitResume: (payload: { reason: string; confirm: true }) => Promise<{
    stop: boolean;
    status?: string;
  }>;
  fetchActualStop: () => Promise<boolean>;
  onLoading?: (loading: boolean) => void;
}

/** Validate input, submit explicit confirmed resume, then always verify actual backend STOP state. */
export async function executeResumeFlow(deps: ResumeFlowDeps): Promise<ResumeFlowResult> {
  if (deps.confirm !== true) {
    return {
      ok: false,
      stop: true,
      status: "blocked",
      message: "Explicit confirmation is required before resuming NEXUS.",
    };
  }
  const checked = validateResumeReason(deps.reason);
  if (!checked.ok) {
    return { ok: false, stop: true, status: "blocked", message: checked.error };
  }

  deps.onLoading?.(true);
  try {
    let submitResult: { stop: boolean; status?: string };
    try {
      submitResult = await deps.submitResume({ reason: checked.reason, confirm: true });
    } catch (err) {
      const detail = err instanceof Error && err.message ? err.message : "resume request failed";
      let actualStop: boolean | null = null;
      try {
        actualStop = await deps.fetchActualStop();
      } catch {
        actualStop = null;
      }
      return {
        ok: false,
        stop: actualStop,
        status: "error",
        message: `Resume failed: ${detail}${actualStop === true ? " (STOP remains active.)" : ""}`,
      };
    }

    let actualStop: boolean;
    try {
      actualStop = await deps.fetchActualStop();
    } catch {
      return {
        ok: false,
        stop: null,
        status: "error",
        message: "Resume response received, but verifying the live STOP state failed.",
      };
    }

    if (actualStop) {
      return {
        ok: false,
        stop: true,
        status: "error",
        message: "STOP is still active according to the backend; resume did not take effect.",
      };
    }

    const already = submitResult.status === "already_resumed";
    return {
      ok: true,
      stop: false,
      status: already ? "already_resumed" : "resumed",
      message: already
        ? "Verified: NEXUS was already resumed (STOP is inactive)."
        : "Verified: emergency STOP cleared and NEXUS resumed.",
    };
  } finally {
    deps.onLoading?.(false);
  }
}
