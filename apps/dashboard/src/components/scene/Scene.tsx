"use client";

import { Canvas, useFrame, useThree } from "@react-three/fiber";
import { Bloom, EffectComposer, SMAA, Vignette } from "@react-three/postprocessing";
import { Component, Suspense, useEffect, useMemo, useRef, useState, type ReactNode,
  type RefObject } from "react";
import * as THREE from "three";
import { nextTier, TIER_SETTINGS, type TierState } from "@/lib/quality";
import { cameraFor, STATIONS, stationActivity, type Station } from "@/lib/scene-map";
import type { AgentState, NexusState } from "@/lib/types";
import { GlbAvatar, ProceduralAvatar } from "./Avatar";
import { Room } from "./Environment";
import { StationModel } from "./Stations";

const KIND_STATION: Record<string, Station> = {
  discover: "scanner", scan: "scanner", repair: "forge", merge_pending: "review",
  create_project: "lab",
};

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

/** Allocated once at the largest tier's size; a tier change only moves the draw range. Rebuilding
 *  it would dispose the old material first, release its shader and compile it again. */
const MAX_PARTICLES = Math.max(...Object.values(TIER_SETTINGS).map((t) => t.particles));

function DataStream({ count, station }: { count: number; station: Station }) {
  const ref = useRef<THREE.Points>(null);
  const stream = useMemo(() => buildStream(MAX_PARTICLES), []);
  useEffect(() => () => {
    stream.geometry.dispose();
    stream.material.dispose();
  }, [stream]);
  useFrame(({ clock }, delta) => {
    const p = ref.current;
    if (!p) return;
    p.geometry.setDrawRange(0, count);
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

/** Average frame time once a second (drives the quality tier). It also publishes the real
 *  per-frame draw calls and triangles, summed over every post-processing pass, as
 *  data-calls / data-triangles on the canvas for the performance gate, and the live geometry,
 *  texture and shader-program counts for the leak gate. */
function FrameMonitor({ onSample }: { onSample: (ms: number) => void }) {
  const acc = useRef({ total: 0, frames: 0 });
  useFrame(({ gl }, delta) => {
    const info = gl.info;
    const calls = info.render.calls;
    const triangles = info.render.triangles;
    info.reset(); // autoReset is off: the totals above cover the whole previous frame
    acc.current.total += delta;
    acc.current.frames += 1;
    if (acc.current.total >= 1) {
      onSample((acc.current.total / acc.current.frames) * 1000);
      acc.current = { total: 0, frames: 0 };
      gl.domElement.dataset.calls = String(calls);
      gl.domElement.dataset.triangles = String(triangles);
      // live GPU resources, for the long-duration leak gate
      gl.domElement.dataset.geometries = String(info.memory.geometries);
      gl.domElement.dataset.textures = String(info.memory.textures);
      gl.domElement.dataset.programs = String(info.programs?.length ?? 0);
    }
  });
  return null;
}

/** three.js removed PCFSoftShadowMap (it swaps in PCFShadowMap at the first shadow render), so
 *  ask for PCFShadowMap directly: the warmed shaders then match the ones the switch uses. */
const SHADOWS = { type: THREE.PCFShadowMap };
const SHADOW_SIDE: Record<number, THREE.Side> = { [THREE.FrontSide]: THREE.BackSide,
  [THREE.BackSide]: THREE.FrontSide, [THREE.DoubleSide]: THREE.DoubleSide };

/** Stand-ins for the shadow pass: one object per depth-shader variant the real pass will need
 *  (plain, skinned or instanced; material side; receiveShadow), sharing the real geometry and
 *  drawn with the same MeshDepthMaterial setup as three's WebGLShadowMap. Its materials are
 *  never disposed: disposing would release the very programs this compiles. */
function shadowPassProxies(scene: THREE.Object3D): THREE.Group {
  const group = new THREE.Group();
  const seen = new Set<string>();
  scene.traverse((o) => {
    const mesh = o as THREE.Mesh;
    if (!mesh.isMesh || !mesh.castShadow || !mesh.visible) return;
    const material = (Array.isArray(mesh.material) ? mesh.material[0] : mesh.material) as
      THREE.Material | undefined;
    if (!material) return;
    const side = material.shadowSide ?? SHADOW_SIDE[material.side] ?? THREE.BackSide;
    const skinned = (mesh as THREE.SkinnedMesh).isSkinnedMesh === true;
    const instanced = (mesh as THREE.InstancedMesh).isInstancedMesh === true;
    const key = `${skinned}|${instanced}|${side}|${mesh.receiveShadow}|${
      Object.keys(mesh.geometry.morphAttributes).length > 0}`;
    if (seen.has(key)) return;
    seen.add(key);
    const depth = new THREE.MeshDepthMaterial({ side });
    let proxy: THREE.Mesh;
    if (skinned) {
      const real = mesh as THREE.SkinnedMesh;
      const sk = new THREE.SkinnedMesh(real.geometry, depth);
      sk.bind(real.skeleton, real.bindMatrix);
      proxy = sk;
    } else if (instanced) {
      const real = mesh as THREE.InstancedMesh;
      const im = new THREE.InstancedMesh(real.geometry, depth, real.count);
      im.instanceMatrix = real.instanceMatrix;
      im.instanceColor = real.instanceColor;
      proxy = im;
    } else {
      proxy = new THREE.Mesh(mesh.geometry, depth);
    }
    proxy.receiveShadow = mesh.receiveShadow;
    group.add(proxy);
  });
  return group;
}

/** Compiles the shader variants that real-time shadows need, in the background, before the
 *  quality tier turns shadows on. Turning them on otherwise recompiles every material in one
 *  frame (measured: ~0.9 s on the RTX A2000). compileAsync uses KHR_parallel_shader_compile;
 *  each material keeps every program it has compiled, so the later switch finds them ready.
 *  Programs are keyed by the render target too: the scene is drawn into the post-processing
 *  buffer (no tone mapping, linear colour), so the warm-up compiles into a render target.
 *  The shadow pass's own depth shaders are compiled through stand-ins (shadowPassProxies).
 *  The renderer and light are changed only for the synchronous part of the call. */
function ShaderWarmup({ keyLight, onReady }: {
  keyLight: RefObject<THREE.DirectionalLight | null>; onReady: () => void;
}) {
  const get = useThree((s) => s.get);
  useEffect(() => {
    let cancelled = false;
    const { gl, scene, camera } = get();
    const light = keyLight.current;
    const before = { enabled: gl.shadowMap.enabled, type: gl.shadowMap.type,
      cast: light?.castShadow ?? false };
    const previousTarget = gl.getRenderTarget();
    const target = new THREE.WebGLRenderTarget(1, 1, { type: THREE.HalfFloatType });
    let compiled: Promise<unknown> = Promise.resolve();
    try {
      gl.setRenderTarget(target);
      gl.shadowMap.enabled = true;
      gl.shadowMap.type = SHADOWS.type;
      if (light) light.castShadow = true;
      const main = gl.compileAsync(scene, camera);
      // the shadow pass draws without a scene, so without fog
      const fog = scene.fog;
      scene.fog = null;
      const proxies = shadowPassProxies(scene);
      let hemi: THREE.Light | undefined;
      scene.traverse((o) => { if ((o as THREE.HemisphereLight).isHemisphereLight) hemi ??= o as THREE.Light; });
      try {
        const steady = gl.compileAsync(proxies, camera, scene);
        // First frame after the switch: three renders the shadow map before it updates the
        // lights, so that pass still sees 0 directional shadows while shadows are on. A
        // hemisphere light flagged castShadow reproduces exactly that (it fills the shadow
        // list but is never counted as a shadow light).
        let first: Promise<unknown> = Promise.resolve();
        if (light && hemi) {
          light.castShadow = false;
          hemi.castShadow = true;
          try {
            first = gl.compileAsync(proxies, camera, scene);
          } finally {
            hemi.castShadow = false;
            light.castShadow = true;
          }
        }
        compiled = Promise.all([main, steady, first]);
      } finally {
        scene.fog = fog;
      }
    } finally {
      gl.shadowMap.enabled = before.enabled;
      gl.shadowMap.type = before.type;
      if (light) light.castShadow = before.cast;
      gl.setRenderTarget(previousTarget);
    }
    const done = () => {
      target.dispose();
      if (!cancelled) onReady();
    };
    compiled.then(done, done);
    return () => { cancelled = true; };
  }, [get, keyLight, onReady]);
  return null;
}

class AvatarBoundary extends Component<{ fallback: ReactNode; children: ReactNode },
  { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() { return this.state.failed ? this.props.fallback : this.props.children; }
}

/* ------------------------------------------------------------------ scene */
const BUSY_STATES = new Set<AgentState>(["discovering", "scanning", "repairing", "reviewing",
  "creating", "working", "coordinating"]);
const CORE_FACING = new THREE.Vector3(0, 0, 10); // at the core the agent faces the operator

export default function Scene({ agent, agentStation, routeStation, state, reduced, avatarUrl,
  avatarLiteUrl, paused, onContextLost, onContextRestored, hovered, onHover, onSelect }: {
  agent: AgentState;
  agentStation: Station;
  routeStation: Station;
  state: NexusState | null;
  reduced: boolean;
  avatarUrl: string | null;
  avatarLiteUrl: string | null;
  paused: boolean;
  onContextLost: () => void;
  onContextRestored: () => void;
  hovered: Station | null;
  onHover: (s: Station | null) => void;
  onSelect: (s: Station) => void;
}) {
  const [tierState, setTierState] = useState<TierState>({ tier: "medium", belowSince: null,
    aboveSince: null });
  const tier = TIER_SETTINGS[tierState.tier];
  // the tier logic runs once a second from FrameMonitor; refs keep it out of render
  const tierRef = useRef(tierState);
  const warm = useRef<"idle" | "warming" | "ready">("idle");
  const [warming, setWarming] = useState(false);
  const keyLight = useRef<THREE.DirectionalLight>(null);
  const onSample = (ms: number) => {
    const current = tierRef.current;
    const next = nextTier(current, ms, performance.now());
    if (TIER_SETTINGS[next.tier].shadows && !TIER_SETTINGS[current.tier].shadows
      && warm.current !== "ready") {
      // hold the current tier (its timers too) until the shadow shaders are compiled
      if (warm.current === "idle") {
        warm.current = "warming";
        setWarming(true);
      }
      return;
    }
    tierRef.current = next;
    setTierState(next);
  };
  const onWarm = useMemo(() => () => {
    warm.current = "ready";
    setWarming(false);
  }, []);
  const [hidden, setHidden] = useState(false);
  const pulses = usePulses(state);
  const activity = useMemo(() => stationActivity(state), [state]);
  const busy = BUSY_STATES.has(agent);
  const avatarTarget = useMemo(() => {
    const [x, , z] = STATIONS[agentStation].position;
    const len = Math.hypot(x, z) || 1;
    if (Math.hypot(x, z) < 0.1) return new THREE.Vector3(1.15, 0, 1.0); // beside the reactor
    return new THREE.Vector3(x - (x / len) * 1.25, 0, z - (z / len) * 1.25);
  }, [agentStation]);
  const facing = useMemo(() => agentStation === "core" ? CORE_FACING
    : new THREE.Vector3(...STATIONS[agentStation].position), [agentStation]);
  const url = tierState.tier === "low" && avatarLiteUrl ? avatarLiteUrl : avatarUrl;

  useEffect(() => {
    const onVis = () => setHidden(document.visibilityState === "hidden");
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, []);
  // R3F force-loses the context of a canvas it disposes (unmount, hot reload): that is not a
  // GPU loss, and must not leave the next canvas hidden. A fresh canvas has a fresh context.
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    onContextRestored();
    return () => { alive.current = false; };
  }, [onContextRestored]);
  useEffect(() => {
    document.body.style.cursor = hovered ? "pointer" : "";
    return () => { document.body.style.cursor = ""; };
  }, [hovered]);
  const hover = onHover;

  const proceduralAvatar = <ProceduralAvatar state={agent} target={avatarTarget}
    facing={facing} reduced={reduced} />;
  const accent = agent === "stopped" ? "#ef4444" : STATIONS[agentStation].color;

  return (
    <Canvas
      className="scene-canvas"
      data-tier={tierState.tier}
      dpr={[1, tier.dpr]}
      shadows={tier.shadows ? SHADOWS : false}
      frameloop={paused || hidden ? "never" : "always"}
      gl={{ antialias: false, powerPreference: "high-performance", alpha: false,
        stencil: false }}
      camera={{ position: [0, 4.6, 9.6], fov: 34, near: 0.1, far: 60 }}
      onPointerMissed={() => hover(null)}
      onCreated={({ gl }) => {
        gl.info.autoReset = false; // FrameMonitor resets once per frame (all passes counted)
        gl.toneMapping = THREE.ACESFilmicToneMapping;
        gl.outputColorSpace = THREE.SRGBColorSpace;
        const canvas = gl.domElement;
        canvas.addEventListener("webglcontextlost", (e) => {
          e.preventDefault();
          if (alive.current) onContextLost();
        });
        canvas.addEventListener("webglcontextrestored", () => onContextRestored());
      }}
    >
      <color attach="background" args={["#04070d"]} />
      <fog attach="fog" args={["#04070d", 11, 26]} />
      <hemisphereLight args={["#9ecbff", "#0b1220", 0.55]} />
      <directionalLight ref={keyLight} position={[4, 8, 6]} intensity={1.6} castShadow={tier.shadows}
        shadow-mapSize={[2048, 2048]} shadow-camera-left={-7} shadow-camera-right={7}
        shadow-camera-top={7} shadow-camera-bottom={-7} shadow-bias={-0.0004} />
      <directionalLight position={[-5, 4, -7]} intensity={0.9} color="#6d8cff" />
      <pointLight position={[0, 2.6, 0]} intensity={5} distance={9} color={accent} />
      <spotLight position={[avatarTarget.x, 4.4, avatarTarget.z + 2.4]} angle={0.42}
        penumbra={0.85} intensity={26} distance={10} color="#e3f1ff"
        target-position={[avatarTarget.x, 1, avatarTarget.z]} />
      <Room accent={accent} busy={busy ? 1 : 0} reduced={reduced} activity={activity}
        repositories={state?.portfolio.repositories ?? 0}
        scanned={state?.portfolio.scanned ?? 0} />
      {(Object.keys(STATIONS) as Station[]).map((s) => (
        <StationModel key={s} station={s} activity={activity[s]}
          focus={s === routeStation} hovered={s === hovered} reduced={reduced}
          pending={state?.autonomy?.pending_approvals ?? 0} onHover={hover}
          onSelect={onSelect} />
      ))}
      {url ? (
        <AvatarBoundary fallback={proceduralAvatar}>
          <Suspense fallback={proceduralAvatar}>
            <GlbAvatar url={url} state={agent} target={avatarTarget} facing={facing}
              reduced={reduced} />
          </Suspense>
        </AvatarBoundary>
      ) : proceduralAvatar}
      {!reduced && busy && tier.particles > 0 && (
        <DataStream count={tier.particles} station={agentStation} />
      )}
      <Pulses pulses={pulses} />
      <CameraRig station={routeStation} reduced={reduced} />
      <FrameMonitor onSample={onSample} />
      {warming && <ShaderWarmup keyLight={keyLight} onReady={onWarm} />}
      {tier.bloom && (
        <EffectComposer multisampling={0}>
          <Bloom luminanceThreshold={0.6} luminanceSmoothing={0.2} intensity={0.9} mipmapBlur />
          <SMAA />
          <Vignette darkness={0.55} offset={0.3} />
        </EffectComposer>
      )}
    </Canvas>
  );
}
