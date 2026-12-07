"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useMemo, useState } from "react";
import { usePrefersReducedMotion, useRenderMode } from "@/lib/client-stores";
import { STATION_ROUTE, STATIONS, STATE_STATION, stationActivity, stationForRoute,
  type Station } from "@/lib/scene-map";
import type { AgentState, NexusState } from "@/lib/types";
import { ErrorBoundary } from "../ErrorBoundary";
import { Fallback2D } from "./Fallback2D";

const Scene = dynamic(() => import("./Scene"), { ssr: false, loading: () => null });
const ORDER: Station[] = ["core", "scanner", "forge", "review", "lab", "vault"];

/** Fixed-size stage (CLS 0). 3D when hardware WebGL exists; designed 2D path otherwise, on
 *  WebGL context loss (until restored) and if the scene throws. The station strip is the
 *  keyboard and screen-reader route to the same views the 3D stations open. */
export function Stage({ avatarUrl, avatarLiteUrl, agent, pathname, state }: {
  avatarUrl: string | null;
  avatarLiteUrl: string | null;
  agent: AgentState;
  pathname: string;
  state: NexusState | null;
}) {
  const render = useRenderMode();
  const reduced = usePrefersReducedMotion();
  const router = useRouter();
  const [lost, setLost] = useState(false);
  const [hovered, setHovered] = useState<Station | null>(null);
  const onLost = useCallback(() => setLost(true), []);
  const onRestored = useCallback(() => setLost(false), []);
  const onSelect = useCallback((s: Station) => router.push(STATION_ROUTE[s].href), [router]);
  const routeStation = stationForRoute(pathname);
  const agentStation = STATE_STATION[agent];
  const activity = useMemo(() => stationActivity(state), [state]);
  const mode = render === null ? "probe" : render.mode === "3d" && !lost ? "3d" : "2d";
  const fallback = (reason: string) => (
    <Fallback2D agentStation={agentStation} routeStation={routeStation} reason={reason}
      reduced={reduced} />
  );

  return (
    <section className="stage" aria-label="Command center" data-mode={mode}
      data-gl={lost ? "lost" : render?.mode ?? "probe"} data-reduced-motion={reduced}>
      {render?.mode === "3d" && (
        <div className="stage-layer" aria-hidden="true" style={{ opacity: lost ? 0 : 1 }}>
          <ErrorBoundary name="3D scene" fallback={() => fallback("3D scene error — 2D mode")}>
            <Scene agent={agent} agentStation={agentStation} routeStation={routeStation}
              state={state} reduced={reduced} avatarUrl={avatarUrl}
              avatarLiteUrl={avatarLiteUrl} paused={lost} onContextLost={onLost}
              onContextRestored={onRestored} hovered={hovered} onHover={setHovered} onSelect={onSelect} />
          </ErrorBoundary>
        </div>
      )}
      {mode === "2d" && fallback(lost ? "WebGL context lost — recovering" : render?.reason ?? "")}
      <nav className="stage-stations" aria-label="Command centre stations">
        <ul>
          {ORDER.map((s) => {
            const a = activity[s];
            return (
              <li key={s}>
                <Link href={STATION_ROUTE[s].href} className="station-chip"
                  data-station={s} data-active={a.active} data-alert={a.alert}
                  data-hover={hovered === s} aria-current={routeStation === s ? "true" : undefined}
                  style={{ "--station": STATIONS[s].color } as React.CSSProperties}
                  onMouseEnter={() => setHovered(s)} onMouseLeave={() => setHovered(null)}
                  onFocus={() => setHovered(s)} onBlur={() => setHovered(null)}>
                  <span className="station-chip-name">{STATIONS[s].label}</span>
                  <span className="station-chip-detail">{a.detail}</span>
                </Link>
              </li>
            );
          })}
        </ul>
      </nav>
      <div className="stage-caption">
        <span>{hovered ? `Open ${STATION_ROUTE[hovered].view}` : STATIONS[routeStation].label}</span>
        <span className="stage-caption-agent">agent at {STATIONS[agentStation].label}</span>
      </div>
    </section>
  );
}
