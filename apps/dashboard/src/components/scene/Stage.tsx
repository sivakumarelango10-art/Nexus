"use client";

import dynamic from "next/dynamic";
import { useCallback, useState } from "react";
import { usePrefersReducedMotion, useRenderMode } from "@/lib/client-stores";
import { STATIONS, STATE_STATION, stationForRoute } from "@/lib/scene-map";
import type { AgentState, NexusState } from "@/lib/types";
import { ErrorBoundary } from "../ErrorBoundary";
import { Fallback2D } from "./Fallback2D";

const Scene = dynamic(() => import("./Scene"), { ssr: false, loading: () => null });

/** Fixed-size stage (CLS 0). 3D when hardware WebGL exists; designed 2D path otherwise, on
 *  WebGL context loss (until restored) and if the scene throws. */
export function Stage({ avatarUrl, agent, pathname, state }: {
  avatarUrl: string | null;
  agent: AgentState;
  pathname: string;
  state: NexusState | null;
}) {
  const render = useRenderMode();
  const reduced = usePrefersReducedMotion();
  const [lost, setLost] = useState(false);
  const onLost = useCallback(() => setLost(true), []);
  const onRestored = useCallback(() => setLost(false), []);
  const routeStation = stationForRoute(pathname);
  const agentStation = STATE_STATION[agent];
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
              state={state} reduced={reduced} avatarUrl={avatarUrl} paused={lost}
              onContextLost={onLost} onContextRestored={onRestored} />
          </ErrorBoundary>
        </div>
      )}
      {mode === "2d" && fallback(lost ? "WebGL context lost — recovering" : render?.reason ?? "")}
      <div className="stage-caption">
        <span>{STATIONS[routeStation].label}</span>
        <span className="stage-caption-agent">agent at {STATIONS[agentStation].label}</span>
      </div>
    </section>
  );
}
