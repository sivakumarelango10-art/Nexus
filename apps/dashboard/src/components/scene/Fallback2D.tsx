import { STATIONS, type Station } from "@/lib/scene-map";

const W = 640;
const H = 240;
const toSvg = (x: number, z: number): [number, number] => [W / 2 + x * 70, H / 2 + z * 30];

/** Same information as the 3D scene, as an SVG map. Used for no-WebGL, software renderers,
 *  context loss and scene errors. */
export function Fallback2D({ agentStation, routeStation, reason, reduced }: {
  agentStation: Station;
  routeStation: Station;
  reason: string;
  reduced: boolean;
}) {
  const [ax, ay] = toSvg(STATIONS[agentStation].position[0], STATIONS[agentStation].position[2]);
  return (
    <div className="fallback2d" data-fallback="2d">
      <svg viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={`Agent is at the ${STATIONS[agentStation].label} station`}>
        <defs>
          <radialGradient id="glow">
            <stop offset="0%" stopColor="#5eead4" stopOpacity="0.9" />
            <stop offset="100%" stopColor="#5eead4" stopOpacity="0" />
          </radialGradient>
        </defs>
        {(Object.keys(STATIONS) as Station[]).map((key) => {
          const s = STATIONS[key];
          const [x, y] = toSvg(s.position[0], s.position[2]);
          const focus = key === routeStation;
          return (
            <g key={key} transform={`translate(${x} ${y})`}>
              <circle r={focus ? 22 : 16} fill="none" stroke={s.color}
                strokeOpacity={focus ? 1 : 0.5} strokeWidth={focus ? 2 : 1} />
              <circle r={4} fill={s.color} />
              <text y={36} textAnchor="middle" className="fallback-label">{s.label}</text>
            </g>
          );
        })}
        <g className="fallback-agent" style={{ transform: `translate(${ax}px, ${ay}px)`,
          transition: reduced ? "none" : "transform 280ms cubic-bezier(0.3, 0, 0, 1)" }}>
          <circle r={26} fill="url(#glow)" />
          <circle r={7} fill="#e2fffb" />
        </g>
      </svg>
      <span className="fallback-reason">{reason}</span>
    </div>
  );
}
