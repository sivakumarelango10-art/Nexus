"use client";

import { Canvas, useFrame, useThree } from "@react-three/fiber";
import { Bloom, EffectComposer, SMAA, Vignette } from "@react-three/postprocessing";
import { Component, Suspense, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import * as THREE from "three";
import { nextTier, TIER_SETTINGS, type TierState } from "@/lib/quality";
import { cameraFor, STATIONS, type Station } from "@/lib/scene-map";
import type { AgentState, NexusState } from "@/lib/types";
import { GlbAvatar, ProceduralAvatar } from "./Avatar";

const KIND_STATION: Record<string, Station> = {
  discover: "scanner", scan: "scanner", repair: "forge", merge_pending: "review",
  create_project: "lab",
};

/* ------------------------------------------------------------------ holographic screen */
const HOLO_VERT = /* glsl */ `
varying vec2 vUv;
void main() {
  vUv = uv;
  gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
}`;
const HOLO_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uTime;
uniform float uIntensity;
varying vec2 vUv;
void main() {
  vec2 c = vUv - 0.5;
  float edge = smoothstep(0.5, 0.44, max(abs(c.x), abs(c.y)));
  float frame = 1.0 - smoothstep(0.0, 0.025, 0.5 - max(abs(c.x), abs(c.y)));
  float scan = 0.55 + 0.45 * sin(vUv.y * 140.0 - uTime * 3.0);
  float rows = step(0.5, fract(vUv.y * 9.0 + 0.2)) * step(0.12, vUv.x) * step(vUv.x, 0.12 +
    0.7 * fract(sin(floor(vUv.y * 9.0) * 12.9898) * 43758.5453));
  float a = (0.10 + 0.22 * rows) * scan * edge + frame * 0.9;
  gl_FragColor = vec4(uColor * uIntensity, a * uIntensity);
}`;

function HoloScreen({ color, active, reduced }: { color: string; active: boolean;
  reduced: boolean }) {
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: HOLO_VERT, fragmentShader: HOLO_FRAG, transparent: true, depthWrite: false,
    blending: THREE.AdditiveBlending, side: THREE.DoubleSide,
    uniforms: { uColor: { value: new THREE.Color(color) }, uTime: { value: 0 },
      uIntensity: { value: 0.6 } },
  }), [color]);
  const mesh = useRef<THREE.Mesh>(null);
  useEffect(() => () => material.dispose(), [material]);
  useFrame(({ clock }, delta) => {
    const m = mesh.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    if (!reduced && u.uTime) u.uTime.value = clock.elapsedTime;
    const goal = active ? 1.6 : 0.6;
    if (u.uIntensity) u.uIntensity.value += (goal - u.uIntensity.value) * (1 - Math.exp(-delta * 4));
  });
  return (
    <mesh ref={mesh} position={[0, 1.55, 0]} material={material}>
      <planeGeometry args={[1.5, 0.9]} />
    </mesh>
  );
}

function Workstation({ station, active, reduced }: { station: Station; active: boolean;
  reduced: boolean }) {
  const s = STATIONS[station];
  const toCenter = Math.atan2(-s.position[0], -s.position[2]);
  return (
    <group position={s.position} rotation={[0, station === "core" ? 0 : toCenter, 0]}>
      <mesh position={[0, 0.42, 0]} receiveShadow castShadow>
        <cylinderGeometry args={[0.55, 0.7, 0.84, 6]} />
        <meshStandardMaterial color="#111827" metalness={0.6} roughness={0.45} />
      </mesh>
      <mesh position={[0, 0.85, 0]} rotation={[-Math.PI / 2, 0, 0]}>
        <ringGeometry args={[0.5, 0.56, 48]} />
        <meshBasicMaterial color={s.color} toneMapped={false} transparent
          opacity={active ? 1 : 0.35} />
      </mesh>
      <HoloScreen color={s.color} active={active} reduced={reduced} />
    </group>
  );
}

function Floor() {
  return (
    <group>
      <mesh rotation={[-Math.PI / 2, 0, 0]} receiveShadow>
        <circleGeometry args={[9, 64]} />
        <meshStandardMaterial color="#070b14" metalness={0.2} roughness={0.85} />
      </mesh>
      <gridHelper args={[18, 36, "#1e3a4c", "#0f1d2a"]} position={[0, 0.002, 0]} />
    </group>
  );
}

/* ------------------------------------------------------------------ data stream particles */
const STREAM_VERT = /* glsl */ `
uniform float uTime;
attribute float aSeed;
varying float vAlpha;
void main() {
  vec3 p = position;
  float t = fract(aSeed + uTime * (0.08 + 0.1 * fract(aSeed * 7.0)));
  p.y = t * 3.2;
  vAlpha = sin(t * 3.14159);
  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  gl_PointSize = (2.0 + 3.0 * fract(aSeed * 13.0)) * (6.0 / -mv.z);
  gl_Position = projectionMatrix * mv;
}`;
const STREAM_FRAG = /* glsl */ `
uniform vec3 uColor;
varying float vAlpha;
void main() {
  float d = length(gl_PointCoord - 0.5);
  float a = smoothstep(0.5, 0.0, d) * vAlpha;
  gl_FragColor = vec4(uColor, a);
}`;

/** Deterministic pseudo-random in [0, 1): keeps render pure and the layout reproducible. */
function hash01(n: number): number {
  const x = Math.sin(n * 127.1 + 311.7) * 43758.5453;
  return x - Math.floor(x);
}

function buildStream(count: number) {
  const g = new THREE.BufferGeometry();
  const positions = new Float32Array(count * 3);
  const seeds = new Float32Array(count);
  for (let i = 0; i < count; i++) {
    const r = 0.15 + Math.sqrt(hash01(i * 3 + 1)) * 0.6;
    const a = hash01(i * 3 + 2) * Math.PI * 2;
    positions[i * 3] = Math.cos(a) * r;
    positions[i * 3 + 2] = Math.sin(a) * r;
    seeds[i] = hash01(i * 3 + 3);
  }
  g.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  g.setAttribute("aSeed", new THREE.BufferAttribute(seeds, 1));
  const m = new THREE.ShaderMaterial({
    vertexShader: STREAM_VERT, fragmentShader: STREAM_FRAG, transparent: true,
    depthWrite: false, blending: THREE.AdditiveBlending,
    uniforms: { uTime: { value: 0 }, uColor: { value: new THREE.Color("#5eead4") } },
  });
  return { geometry: g, material: m };
}

const TMP_COLOR = new THREE.Color();

function DataStream({ count, station }: { count: number; station: Station }) {
  const ref = useRef<THREE.Points>(null);
  const stream = useMemo(() => buildStream(count), [count]);
  useEffect(() => () => {
    stream.geometry.dispose();
    stream.material.dispose();
  }, [stream]);
  useFrame(({ clock }, delta) => {
    const p = ref.current;
    if (!p) return;
    const [x, , z] = STATIONS[station].position;
    const k = 1 - Math.exp(-delta * 3);
    p.position.x += (x - p.position.x) * k;
    p.position.z += (z - p.position.z) * k;
    const u = (p.material as THREE.ShaderMaterial).uniforms;
    if (u.uTime) u.uTime.value = clock.elapsedTime;
    if (u.uColor) (u.uColor.value as THREE.Color).lerp(TMP_COLOR.set(STATIONS[station].color), k);
  });
  return <points ref={ref} geometry={stream.geometry} material={stream.material}
    frustumCulled={false} />;
}

/* ------------------------------------------------------------------ event pulses */
interface Pulse { id: number; station: Station; color: string; start: number }

function Pulses({ pulses }: { pulses: Pulse[] }) {
  return <>{pulses.map((p) => <PulseRing key={p.id} pulse={p} />)}</>;
}

function PulseRing({ pulse }: { pulse: Pulse }) {
  const ref = useRef<THREE.Mesh>(null);
  const mat = useRef<THREE.MeshBasicMaterial>(null);
  useFrame(() => {
    const k = Math.min(1, (performance.now() - pulse.start) / 600);
    const eased = 1 - Math.pow(1 - k, 3);
    ref.current?.scale.setScalar(0.3 + eased * 2.6);
    if (mat.current) mat.current.opacity = 1 - k;
  });
  const [x, , z] = STATIONS[pulse.station].position;
  return (
    <mesh ref={ref} position={[x, 0.03, z]} rotation={[-Math.PI / 2, 0, 0]}>
      <ringGeometry args={[0.92, 1, 64]} />
      <meshBasicMaterial ref={mat} color={pulse.color} transparent toneMapped={false}
        depthWrite={false} />
    </mesh>
  );
}

function usePulses(state: NexusState | null): Pulse[] {
  const [pulses, setPulses] = useState<Pulse[]>([]);
  const seen = useRef<Map<number, string> | null>(null);
  const counter = useRef(0);
  useEffect(() => {
    if (!state) return;
    const previous = seen.current;
    const next = new Map(state.jobs.map((j) => [j.id, j.status]));
    seen.current = next;
    if (!previous) return; // first frame: no events, only a baseline
    const fresh: Pulse[] = [];
    for (const job of state.jobs) {
      const before = previous.get(job.id);
      if (before && before !== job.status && (job.status === "succeeded" ||
          job.status === "failed")) {
        fresh.push({ id: ++counter.current, station: KIND_STATION[job.kind] ?? "core",
          color: job.status === "succeeded" ? "#34d399" : "#f87171", start: performance.now() });
      }
    }
    if (fresh.length === 0) return;
    const timer = setTimeout(() => setPulses((p) => [...p, ...fresh].slice(-6)), 0);
    const cleanup = setTimeout(() => setPulses((p) => p.filter((x) => !fresh.includes(x))), 700);
    return () => { clearTimeout(timer); clearTimeout(cleanup); };
  }, [state]);
  return pulses;
}

/* ------------------------------------------------------------------ camera + quality */
function CameraRig({ station, reduced }: { station: Station; reduced: boolean }) {
  const { camera } = useThree();
  const lookAt = useRef(new THREE.Vector3(0, 0.9, 0));
  const first = useRef(true);
  useFrame((_, delta) => {
    const goal = cameraFor(station);
    const pos = new THREE.Vector3(...goal.position);
    const tgt = new THREE.Vector3(...goal.target);
    if (reduced || first.current) {
      camera.position.copy(pos); // reduced motion: camera cuts instead of flights
      lookAt.current.copy(tgt);
      first.current = false;
    } else {
      const k = 1 - Math.exp(-delta * 2.2); // critically damped, interruptible
      camera.position.lerp(pos, k);
      lookAt.current.lerp(tgt, k);
    }
    camera.lookAt(lookAt.current);
  });
  return null;
}

function FrameMonitor({ onSample }: { onSample: (ms: number) => void }) {
  const acc = useRef({ total: 0, frames: 0 });
  useFrame((_, delta) => {
    acc.current.total += delta;
    acc.current.frames += 1;
    if (acc.current.total >= 1) {
      onSample((acc.current.total / acc.current.frames) * 1000);
      acc.current = { total: 0, frames: 0 };
    }
  });
  return null;
}

class AvatarBoundary extends Component<{ fallback: ReactNode; children: ReactNode },
  { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() { return this.state.failed ? this.props.fallback : this.props.children; }
}

/* ------------------------------------------------------------------ scene */
export default function Scene({ agent, agentStation, routeStation, state, reduced, avatarUrl,
  paused, onContextLost, onContextRestored }: {
  agent: AgentState;
  agentStation: Station;
  routeStation: Station;
  state: NexusState | null;
  reduced: boolean;
  avatarUrl: string | null;
  paused: boolean;
  onContextLost: () => void;
  onContextRestored: () => void;
}) {
  const [tierState, setTierState] = useState<TierState>({ tier: "medium", belowSince: null,
    aboveSince: null });
  const tier = TIER_SETTINGS[tierState.tier];
  const [hidden, setHidden] = useState(false);
  const pulses = usePulses(state);
  const avatarTarget = useMemo(() => {
    const [x, , z] = STATIONS[agentStation].position;
    const len = Math.hypot(x, z) || 1;
    return new THREE.Vector3(x - (x / len) * 0.95, 0, z - (z / len) * 0.95 + (len < 0.1 ? 1 : 0));
  }, [agentStation]);

  useEffect(() => {
    const onVis = () => setHidden(document.visibilityState === "hidden");
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);

  const proceduralAvatar = <ProceduralAvatar state={agent} target={avatarTarget}
    reduced={reduced} />;

  return (
    <Canvas
      className="scene-canvas"
      data-tier={tierState.tier}
      dpr={[1, tier.dpr]}
      shadows={tier.shadows}
      frameloop={paused || hidden ? "never" : "always"}
      gl={{ antialias: false, powerPreference: "high-performance", alpha: false,
        stencil: false }}
      camera={{ position: [0, 4.3, 8.4], fov: 40, near: 0.1, far: 60 }}
      onCreated={({ gl }) => {
        gl.toneMapping = THREE.ACESFilmicToneMapping;
        gl.outputColorSpace = THREE.SRGBColorSpace;
        const canvas = gl.domElement;
        canvas.addEventListener("webglcontextlost", (e) => { e.preventDefault(); onContextLost(); });
        canvas.addEventListener("webglcontextrestored", () => onContextRestored());
      }}
    >
      <color attach="background" args={["#05080f"]} />
      <fog attach="fog" args={["#05080f", 9, 22]} />
      <hemisphereLight args={["#9ecbff", "#05080f", 0.45]} />
      <directionalLight position={[4, 7, 5]} intensity={1.4} castShadow={tier.shadows}
        shadow-mapSize={[2048, 2048]} />
      <pointLight position={[0, 2.5, 0]} intensity={6} distance={9}
        color={STATIONS[agentStation].color} />
      <spotLight position={[avatarTarget.x, 4.2, avatarTarget.z + 2.2]} angle={0.45}
        penumbra={0.8} intensity={22} distance={9} color="#cfe8ff"
        target-position={[avatarTarget.x, 1, avatarTarget.z]} />
      <Floor />
      {(Object.keys(STATIONS) as Station[]).map((s) => (
        <Workstation key={s} station={s} active={s === agentStation || s === routeStation}
          reduced={reduced} />
      ))}
      {avatarUrl ? (
        <AvatarBoundary fallback={proceduralAvatar}>
          <Suspense fallback={proceduralAvatar}>
            <GlbAvatar url={avatarUrl} state={agent} target={avatarTarget} reduced={reduced} />
          </Suspense>
        </AvatarBoundary>
      ) : proceduralAvatar}
      {!reduced && tier.particles > 0 && <DataStream count={tier.particles} station={agentStation} />}
      <Pulses pulses={pulses} />
      <CameraRig station={routeStation} reduced={reduced} />
      <FrameMonitor onSample={(ms) => setTierState((s) => nextTier(s, ms, performance.now()))} />
      {tier.bloom && (
        <EffectComposer multisampling={0}>
          <Bloom luminanceThreshold={0.55} luminanceSmoothing={0.2} intensity={0.85} mipmapBlur />
          <SMAA />
          <Vignette darkness={0.5} offset={0.32} />
        </EffectComposer>
      )}
    </Canvas>
  );
}
