import type { SelfCare, SelfProblemState, SelfUpdateRow, SelfUpdateStatus } from "./types";

export const UPDATE_STATUS: Record<SelfUpdateStatus, string> = {
  preparing: "Being tested in a separate copy", switching: "Being installed",
  installed: "Installed", failed: "Not installed: nothing was changed",
  rolled_back: "Failed: the old version is running again",
  rollback_failed: "Failed, and going back failed too",
};

export const PROBLEM_STATE: Record<SelfProblemState, string> = {
  open: "Not looked at yet", working: "A fix is being prepared", prepared: "A fix is ready",
  not_fixed: "No fix found", fixed: "Fixed", dismissed: "Dismissed",
};

export const runningUpdate = (rows: SelfUpdateRow[]): SelfUpdateRow | undefined =>
  rows.find((r) => r.status === "preparing" || r.status === "switching");

/** Something is being worked on, so the page looks again every few seconds. */
export const inProgress = (care: SelfCare): boolean =>
  runningUpdate(care.update.updates) !== undefined
  || care.repair.problems.some((p) => p.state === "working");

/** One sentence about the newest version. */
export function headline(update: SelfCare["update"]): string {
  if (!update.installed.sha) return "This installation can't update itself.";
  if (!update.check) return "NEXUS has not looked for a newer version yet.";
  switch (update.check.state) {
    case "current": return "You have the newest version.";
    case "ready": return "A newer version is ready to install.";
    case "waiting": return "A newer version is still being tested on GitHub.";
    default: return "A newer version can't be installed yet.";
  }
}

export function duration(seconds: number | undefined): string {
  if (seconds === undefined) return "";
  return seconds < 60 ? `${Math.round(seconds)} s`
    : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}
