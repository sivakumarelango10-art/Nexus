import type { AgentState, NexusState } from "./types";

/** Workstations in the command center; routes and agent states both map onto them. */
export type Station = "core" | "scanner" | "forge" | "review" | "lab" | "vault";

const LIGHT = "#f4f4f4";

export const STATIONS: Record<Station, { position: [number, number, number]; color: string;
  label: string }> = {
  // White light on black: a station only takes a colour when something is wrong there.
  // A horseshoe that opens toward the camera: every station is visible in the wide stage.
  core: { position: [0, 0, 0], color: LIGHT, label: "Core" },
  scanner: { position: [-3.3, 0, -2.3], color: LIGHT, label: "Scanner" },
  forge: { position: [3.3, 0, -2.3], color: LIGHT, label: "Repair forge" },
  review: { position: [5.0, 0, 0.5], color: LIGHT, label: "Merge gate" },
  lab: { position: [-5.0, 0, 0.5], color: LIGHT, label: "Project lab" },
  vault: { position: [0, 0, -3.9], color: LIGHT, label: "Audit vault" },
};

export const STATE_STATION: Record<AgentState, Station> = {
  idle: "core", working: "core", discovering: "scanner", scanning: "scanner",
  repairing: "forge", reviewing: "review", creating: "lab", stopped: "vault",
  coordinating: "core",
};

export const ROUTE_STATION: Record<string, Station> = {
  "/": "core", "/chat": "core", "/agents": "core", "/memory": "vault", "/repositories": "scanner", "/tasks": "forge", "/autonomy": "review", "/projects": "lab",
  "/providers": "core", "/integrations": "core", "/updates": "forge", "/security": "vault", "/notifications": "vault",
};

export function stationForRoute(pathname: string): Station {
  const key = Object.keys(ROUTE_STATION).filter((r) => r === "/" ? pathname === "/" :
    pathname.startsWith(r)).sort((a, b) => b.length - a.length)[0];
  return key ? (ROUTE_STATION[key] as Station) : "core";
}

/** Camera looks at the station the user navigated to; the avatar walks to where the work is. */
export function cameraFor(station: Station): { position: [number, number, number];
  target: [number, number, number] } {
  const [x, , z] = STATIONS[station].position;
  if (station === "core") return { position: [0, 4.6, 9.6], target: [0, 0.9, -1.2] };
  // the vault stands straight behind the core: look past the reactor, not through it
  if (station === "vault") return { position: [2.2, 3.8, 1.4], target: [0, 1.1, z - 0.3] };
  return { position: [x * 0.8, 3.5, z + 7.0], target: [x, 1.1, z - 0.3] };
}

/** Where clicking a station takes the operator (the same views the sidebar links to). */
export const STATION_ROUTE: Record<Station, { href: string; view: string }> = {
  core: { href: "/agents", view: "Agents" },
  scanner: { href: "/repositories", view: "Repositories" },
  forge: { href: "/tasks", view: "Autonomous tasks" },
  review: { href: "/autonomy", view: "Autonomy & approvals" },
  lab: { href: "/projects", view: "Project creator" },
  vault: { href: "/security", view: "Security & audit" },
};

export interface StationActivity {
  /** Real work is happening here now (drives motion; nothing animates as "busy" otherwise). */
  active: boolean;
  /** 0..1 intensity from real counts. */
  level: number;
  /** Short factual line, e.g. "2 scans running". */
  detail: string;
  /** Needs the operator (approvals waiting, emergency stop). */
  alert: boolean;
}

const ACTIVE_JOB = new Set(["running", "queued", "retry"]);
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** Station activity derived only from the live state; with no state everything is at rest. */
export function stationActivity(state: NexusState | null): Record<Station, StationActivity> {
  const rest = (detail: string): StationActivity => ({ active: false, level: 0, detail,
    alert: false });
  if (!state) {
    return { core: rest("waiting for data"), scanner: rest("waiting for data"),
      forge: rest("waiting for data"), review: rest("waiting for data"),
      lab: rest("waiting for data"), vault: rest("waiting for data") };
  }
  const jobs = (kinds: string[]) => state.jobs.filter((j) => kinds.includes(j.kind) &&
    ACTIVE_JOB.has(j.status)).length;
  const at = STATE_STATION[state.agent.state];
  const busy = state.agent.state !== "idle" && state.agent.state !== "stopped";
  const level = (n: number) => Math.min(1, n / 3);
  const make = (station: Station, n: number, detail: string, alert = false): StationActivity => {
    const here = busy && at === station;
    return { active: n > 0 || here, level: Math.max(level(n), here ? 0.6 : 0), detail, alert };
  };
  const tasks = state.agents?.running_tasks ?? 0;
  const scans = jobs(["scan", "discover"]);
  const repairs = jobs(["repair"]);
  const approvals = state.autonomy?.pending_approvals ?? 0;
  const creates = jobs(["create_project"]);
  const unread = state.notifications?.unread ?? 0;
  const { scanned, repositories } = state.portfolio;
  return {
    core: make("core", tasks, tasks ? `${plural(tasks, "agent task")} running`
      : `${plural(state.agents?.active_goals ?? 0, "active goal")}`),
    scanner: make("scanner", scans, scans ? `${plural(scans, "scan")} in progress`
      : `${scanned}/${repositories} repositories scanned`),
    forge: make("forge", repairs, repairs ? `${plural(repairs, "repair")} in progress`
      : `${plural(state.repairs.length, "recent repair")}`),
    review: make("review", approvals, approvals ? `${plural(approvals, "approval")} waiting`
      : "no approvals waiting", approvals > 0),
    lab: make("lab", creates, creates ? `${plural(creates, "project")} being created`
      : `${plural(state.ideas.length, "idea")}`),
    vault: { ...make("vault", 0, state.stop ? "emergency stop engaged"
      : `${plural(unread, "unread alert")}`, state.stop), active: state.stop },
  };
}
