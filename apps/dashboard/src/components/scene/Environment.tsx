"use client";

import { Environment as EnvLighting, Lightformer } from "@react-three/drei";
import { useFrame } from "@react-three/fiber";
import { useEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import { STATIONS, type Station, type StationActivity } from "@/lib/scene-map";

/* ------------------------------------------------------------------ hex floor */
const FLOOR_VERT = /* glsl */ `
varying vec3 vWorld;
void main() {
  vec4 w = modelMatrix * vec4(position, 1.0);
  vWorld = w.xyz;
  gl_Position = projectionMatrix * viewMatrix * w;
}`;
const FLOOR_FRAG = /* glsl */ `
uniform vec3 uAccent;
uniform float uTime;
uniform float uBusy;
varying vec3 vWorld;
float hexDist(vec2 p) { p = abs(p); return max(dot(p, normalize(vec2(1.0, 1.732))), p.x); }
vec2 hexCell(vec2 uv) {
  vec2 r = vec2(1.0, 1.732);
  vec2 h = r * 0.5;
  vec2 a = mod(uv, r) - h;
  vec2 b = mod(uv - h, r) - h;
  return dot(a, a) < dot(b, b) ? a : b;
}
void main() {
  float r = length(vWorld.xz);
  vec2 cell = hexCell(vWorld.xz * 1.5);
  float edge = smoothstep(0.455, 0.5, hexDist(cell));
  float near = smoothstep(10.0, 1.5, r);
  // A slow outward wave only while the agent is working (uBusy 0 = at rest, floor is still).
  float wave = uBusy * smoothstep(0.6, 1.0, sin(r * 1.6 - uTime * 1.4)) * near;
  vec3 col = vec3(0.012, 0.018, 0.032) + vec3(0.015, 0.024, 0.04) * smoothstep(7.0, 0.0, r);
  col += uAccent * edge * (0.035 + 0.11 * near + 0.12 * wave);
  col += uAccent * 0.06 * smoothstep(2.4, 0.0, r);
  float rim = smoothstep(0.06, 0.0, abs(r - 5.6));
  col += uAccent * rim * 0.22;
  gl_FragColor = vec4(col, 1.0);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
}`;

function Floor({ accent, busy, reduced }: { accent: string; busy: number; reduced: boolean }) {
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: FLOOR_VERT, fragmentShader: FLOOR_FRAG,
    uniforms: { uAccent: { value: new THREE.Color(accent) }, uTime: { value: 0 },
      uBusy: { value: 0 } },
  }), []); // eslint-disable-line react-hooks/exhaustive-deps -- colour eases in useFrame
  useEffect(() => () => material.dispose(), [material]);
  const goal = useMemo(() => new THREE.Color(), []);
  const mesh = useRef<THREE.Mesh>(null);
  useFrame(({ clock }, delta) => {
    const m = mesh.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    const k = 1 - Math.exp(-delta * 2);
    (u.uAccent!.value as THREE.Color).lerp(goal.set(accent), k);
    u.uBusy!.value += ((reduced ? 0 : busy) - u.uBusy!.value) * k;
    if (!reduced) u.uTime!.value = clock.elapsedTime;
  });
  return (
    <group>
      <mesh ref={mesh} rotation={[-Math.PI / 2, 0, 0]} material={material}>
        <circleGeometry args={[14, 96]} />
      </mesh>
      {/* receives real-time shadows on the high tier; invisible otherwise */}
      <mesh rotation={[-Math.PI / 2, 0, 0]} position={[0, 0.003, 0]} receiveShadow>
        <circleGeometry args={[7, 64]} />
        <shadowMaterial transparent opacity={0.45} />
      </mesh>
    </group>
  );
}

/* ------------------------------------------------------------------ central dais */
function Dais() {
  return (
    <group>
      <mesh position={[0, 0.04, 0]} receiveShadow>
        <cylinderGeometry args={[1.75, 1.85, 0.08, 6]} />
        <meshStandardMaterial color="#0b1220" metalness={0.75} roughness={0.35} />
      </mesh>
      <mesh position={[0, 0.082, 0]} rotation={[-Math.PI / 2, 0, Math.PI / 6]}>
        <ringGeometry args={[1.62, 1.68, 6]} />
        <meshBasicMaterial color="#5eead4" toneMapped={false} transparent opacity={0.55} />
      </mesh>
    </group>
  );
}

/* ------------------------------------------------------------------ conduits core → station */
const CONDUIT_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uTime;
uniform float uFlow;
uniform float uBase;
varying vec2 vUv;
void main() {
  float side = smoothstep(0.5, 0.15, abs(vUv.y - 0.5));
  float dash = smoothstep(0.55, 1.0, fract(vUv.x * 6.0 - uTime * 0.9));
  float a = side * (uBase + uFlow * dash * 0.9);
  gl_FragColor = vec4(uColor, a);
}`;
const PLAIN_VERT = /* glsl */ `
varying vec2 vUv;
void main() { vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;

function Conduit({ station, activity, reduced }: { station: Station; activity: StationActivity;
  reduced: boolean }) {
  const [x, , z] = STATIONS[station].position;
  const length = Math.hypot(x, z) - 2.6;
  const angle = Math.atan2(z, x);
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: PLAIN_VERT, fragmentShader: CONDUIT_FRAG, transparent: true,
    depthWrite: false, blending: THREE.AdditiveBlending,
    uniforms: { uColor: { value: new THREE.Color(STATIONS[station].color) },
      uTime: { value: 0 }, uFlow: { value: 0 }, uBase: { value: 0.12 } },
  }), [station]);
  useEffect(() => () => material.dispose(), [material]);
  const mesh = useRef<THREE.Mesh>(null);
  useFrame(({ clock }, delta) => {
    const m = mesh.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    const goal = activity.active ? 0.4 + activity.level * 0.6 : 0;
    u.uFlow!.value += (goal - u.uFlow!.value) * (1 - Math.exp(-delta * 3));
    if (!reduced) u.uTime!.value = clock.elapsedTime;
  });
  const mid = 1.75 + length / 2;
  return (
    <mesh ref={mesh} position={[Math.cos(angle) * mid, 0.006, Math.sin(angle) * mid]}
      rotation={[-Math.PI / 2, 0, -angle]} material={material}>
      <planeGeometry args={[Math.max(0.2, length), 0.16]} />
    </mesh>
  );
}

/* ------------------------------------------------------------------ perimeter */
const PILLARS = 14;
function Perimeter() {
  const pillars = useRef<THREE.InstancedMesh>(null);
  const strips = useRef<THREE.InstancedMesh>(null);
  useEffect(() => {
    const m = new THREE.Matrix4();
    const q = new THREE.Quaternion();
    let n = 0;
    for (let i = 0; i < PILLARS; i++) {
      const a = (i / PILLARS) * Math.PI * 2 + Math.PI / PILLARS;
      if (Math.sin(a) > 0.2) continue; // no pillars between the camera and the stations
      const pos = new THREE.Vector3(Math.cos(a) * 10, 2.6, Math.sin(a) * 10);
      q.setFromAxisAngle(new THREE.Vector3(0, 1, 0), -a);
      pillars.current?.setMatrixAt(n, m.compose(pos, q, new THREE.Vector3(1, 1, 1)));
      const inner = new THREE.Vector3(Math.cos(a) * 9.68, 2.6, Math.sin(a) * 9.68);
      strips.current?.setMatrixAt(n, m.compose(inner, q, new THREE.Vector3(1, 1, 1)));
      n++;
    }
    for (const mesh of [pillars.current, strips.current]) {
      if (!mesh) continue;
      mesh.count = n;
      mesh.instanceMatrix.needsUpdate = true;
    }
  }, []);
  return (
    <group>
      <instancedMesh ref={pillars} args={[undefined, undefined, PILLARS]}>
        <boxGeometry args={[0.6, 5.2, 0.7]} />
        <meshStandardMaterial color="#0d1524" metalness={0.8} roughness={0.4} />
      </instancedMesh>
      <instancedMesh ref={strips} args={[undefined, undefined, PILLARS]}>
        <boxGeometry args={[0.04, 4.2, 0.04]} />
        <meshBasicMaterial color="#2dd4bf" toneMapped={false} transparent opacity={0.55} />
      </instancedMesh>
      <mesh position={[0, 3, 0]}>
        <cylinderGeometry args={[12.5, 12.5, 8, 48, 1, true]} />
        <meshStandardMaterial color="#060a13" metalness={0.3} roughness={0.9}
          side={THREE.BackSide} />
      </mesh>
    </group>
  );
}

/* ------------------------------------------------------------------ fleet wall */
/** One tile per repository NEXUS tracks; a lit tile is a scanned repository. Real counts only. */
function FleetWall({ repositories, scanned }: { repositories: number; scanned: number }) {
  const ref = useRef<THREE.InstancedMesh>(null);
  const count = Math.max(1, Math.min(160, repositories));
  const cols = Math.min(16, count);
  useEffect(() => {
    const mesh = ref.current;
    if (!mesh) return;
    const m = new THREE.Matrix4();
    const q = new THREE.Quaternion();
    const lit = new THREE.Color("#5eead4");
    const dim = new THREE.Color("#1e293b");
    for (let i = 0; i < count; i++) {
      const col = i % cols;
      const row = Math.floor(i / cols);
      const a = ((col - (cols - 1) / 2) / cols) * 1.1; // curved: tiles follow an arc
      const pos = new THREE.Vector3(Math.sin(a) * 9.2, 2.9 - row * 0.34,
        -Math.cos(a) * 9.2);
      q.setFromAxisAngle(new THREE.Vector3(0, 1, 0), -a);
      mesh.setMatrixAt(i, m.compose(pos, q, new THREE.Vector3(1, 1, 1)));
      mesh.setColorAt(i, i < scanned ? lit : dim);
    }
    mesh.count = repositories > 0 ? count : 0;
    mesh.instanceMatrix.needsUpdate = true;
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
  }, [count, cols, scanned, repositories]);
  return (
    <instancedMesh ref={ref} args={[undefined, undefined, 160]}>
      <planeGeometry args={[0.5, 0.26]} />
      <meshBasicMaterial toneMapped={false} transparent opacity={0.85} fog={false} />
    </instancedMesh>
  );
}

/* ------------------------------------------------------------------ image-based lighting */
/** Local studio environment rendered once from light formers (no HDRI download). */
function Studio() {
  return (
    <EnvLighting resolution={256} frames={1} environmentIntensity={0.9}>
      <Lightformer form="rect" intensity={2.2} color="#cfe8ff" position={[0, 6, 2]}
        rotation-x={Math.PI / 2} scale={[8, 3, 1]} />
      <Lightformer form="rect" intensity={1.4} color="#5eead4" position={[-6, 2, 0]}
        rotation-y={Math.PI / 2} scale={[6, 2, 1]} />
      <Lightformer form="rect" intensity={1.1} color="#818cf8" position={[6, 2, -2]}
        rotation-y={-Math.PI / 2} scale={[6, 2, 1]} />
      <Lightformer form="ring" intensity={0.8} color="#38bdf8" position={[0, 2, -8]}
        scale={4} />
    </EnvLighting>
  );
}

export function Room({ accent, busy, reduced, activity, repositories, scanned }: {
  accent: string;
  busy: number;
  reduced: boolean;
  activity: Record<Station, StationActivity>;
  repositories: number;
  scanned: number;
}) {
  return (
    <group>
      <Studio />
      <Floor accent={accent} busy={busy} reduced={reduced} />
      <Dais />
      {(Object.keys(STATIONS) as Station[]).filter((s) => s !== "core").map((s) => (
        <Conduit key={s} station={s} activity={activity[s]} reduced={reduced} />
      ))}
      <Perimeter />
      <FleetWall repositories={repositories} scanned={scanned} />
    </group>
  );
}
