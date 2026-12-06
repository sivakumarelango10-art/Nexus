import type { AgentState } from "./types";

/** Workstations in the command center; routes and agent states both map onto them. */
export type Station = "core" | "scanner" | "forge" | "review" | "lab" | "vault";

export const STATIONS: Record<Station, { position: [number, number, number]; color: string;
  label: string }> = {
  core: { position: [0, 0, 0], color: "#5eead4", label: "Core" },
  scanner: { position: [-3.4, 0, -1.2], color: "#38bdf8", label: "Scanner" },
  forge: { position: [3.4, 0, -1.2], color: "#f59e0b", label: "Repair forge" },
  review: { position: [2.2, 0, 2.4], color: "#a78bfa", label: "Merge gate" },
  lab: { position: [-2.2, 0, 2.4], color: "#f472b6", label: "Project lab" },
  vault: { position: [0, 0, -3.4], color: "#94a3b8", label: "Audit vault" },
};

export const STATE_STATION: Record<AgentState, Station> = {
  idle: "core", working: "core", discovering: "scanner", scanning: "scanner",
  repairing: "forge", reviewing: "review", creating: "lab", stopped: "vault",
  coordinating: "core",
};

export const ROUTE_STATION: Record<string, Station> = {
  "/": "core", "/agents": "core", "/memory": "vault", "/repositories": "scanner", "/tasks": "forge", "/autonomy": "review", "/projects": "lab",
  "/providers": "core", "/security": "vault", "/notifications": "vault",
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
  return { position: [x * 0.45, 4.3, z * 0.45 + 8.4], target: [x * 0.7, 0.8, z * 0.7 - 0.4] };
}
