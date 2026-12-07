"use client";

import { RoundedBox } from "@react-three/drei";
import { useFrame, type ThreeEvent } from "@react-three/fiber";
import { useEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import { STATIONS, type Station, type StationActivity } from "@/lib/scene-map";

/* Every station animates only from real activity (MOTION_VFX_STANDARD §1): at rest it is still
 * and dim; with work running it moves, faster and brighter with the real count. */

const ALERT = "#f59e0b";
const STOP = "#ef4444";
const ease = (delta: number, rate: number) => 1 - Math.exp(-delta * rate);

/* ------------------------------------------------------------------ holographic screen */
const HOLO_VERT = /* glsl */ `
varying vec2 vUv;
void main() { vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;
const HOLO_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uTime;
uniform float uIntensity;
uniform float uFill;
varying vec2 vUv;
void main() {
  vec2 c = vUv - 0.5;
  float box = max(abs(c.x), abs(c.y));
  float edge = smoothstep(0.5, 0.44, box);
  float frame = 1.0 - smoothstep(0.0, 0.02, 0.5 - box);
  float corner = step(0.36, abs(c.x)) * step(0.36, abs(c.y)) * frame * 1.5;
  float scan = 0.7 + 0.3 * sin(vUv.y * 160.0 - uTime * 3.0);
  float row = floor(vUv.y * 8.0);
  float len = 0.15 + 0.75 * fract(sin(row * 12.9898 + 3.0) * 43758.5453);
  float bars = step(0.5, fract(vUv.y * 8.0 + 0.25)) * step(0.1, vUv.x) *
    step(vUv.x, 0.1 + len * uFill) * step(0.12, vUv.y) * step(vUv.y, 0.88);
  float fres = pow(box * 2.0, 3.0) * 0.12;
  float a = ((0.05 + 0.3 * bars) * scan + fres) * edge + frame * 0.75 + corner;
  gl_FragColor = vec4(uColor * uIntensity, a * uIntensity);
}`;

function HoloScreen({ color, activity, highlight, reduced, position, size = [1.4, 0.82] }: {
  color: string; activity: StationActivity; highlight: boolean; reduced: boolean;
  position: [number, number, number]; size?: [number, number];
}) {
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: HOLO_VERT, fragmentShader: HOLO_FRAG, transparent: true, depthWrite: false,
    blending: THREE.AdditiveBlending, side: THREE.DoubleSide,
    uniforms: { uColor: { value: new THREE.Color(color) }, uTime: { value: 0 },
      uIntensity: { value: 0.5 }, uFill: { value: 0.3 } },
  }), [color]);
  useEffect(() => () => material.dispose(), [material]);
  const mesh = useRef<THREE.Mesh>(null);
  const time = useRef(0);
  useFrame((_, delta) => {
    const m = mesh.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    if (!reduced && activity.active) time.current += delta; // scanlines move only while busy
    u.uTime!.value = time.current;
    const goal = (activity.active ? 1.25 : 0.55) + (highlight ? 0.45 : 0);
    u.uIntensity!.value += (goal - u.uIntensity!.value) * ease(delta, 4);
    const fill = 0.3 + 0.7 * activity.level;
    u.uFill!.value += (fill - u.uFill!.value) * ease(delta, 3);
  });
  return (
    <mesh ref={mesh} position={position} material={material}>
      <planeGeometry args={size} />
    </mesh>
  );
}

/* ------------------------------------------------------------------ shared parts */
function StatusRing({ color, activity, highlight, radius = 0.95 }: {
  color: string; activity: StationActivity; highlight: boolean; radius?: number;
}) {
  const mat = useRef<THREE.MeshBasicMaterial>(null);
  const goal = useMemo(() => new THREE.Color(), []);
  useFrame((_, delta) => {
    const m = mat.current;
    if (!m) return;
    m.color.lerp(goal.set(activity.alert ? (activity.detail.includes("stop") ? STOP : ALERT)
      : color), ease(delta, 4));
    const o = highlight ? 1 : activity.active ? 0.8 : 0.3;
    m.opacity += (o - m.opacity) * ease(delta, 6);
  });
  return (
    <mesh position={[0, 0.012, 0]} rotation={[-Math.PI / 2, 0, 0]}>
      <ringGeometry args={[radius, radius + 0.05, 64]} />
      <meshBasicMaterial ref={mat} color={color} toneMapped={false} transparent opacity={0.3}
        depthWrite={false} />
    </mesh>
  );
}

const DARK = { color: "#1a2436", metalness: 0.7, roughness: 0.34 } as const;
const PANEL = { color: "#34465f", metalness: 0.6, roughness: 0.36 } as const;

function Glow({ color, activity, base = 1.2, boost = 2.4, children }: {
  color: string; activity: StationActivity; base?: number; boost?: number;
  children: React.ReactNode;
}) {
  const ref = useRef<THREE.MeshStandardMaterial>(null);
  const goal = useMemo(() => new THREE.Color(), []);
  useFrame((_, delta) => {
    const m = ref.current;
    if (!m) return;
    m.emissive.lerp(goal.set(activity.alert ? (activity.detail.includes("stop") ? STOP : ALERT)
      : color), ease(delta, 4));
    const i = activity.active ? base + boost * activity.level : base * 0.45;
    m.emissiveIntensity += (i - m.emissiveIntensity) * ease(delta, 4);
  });
  return (
    <mesh>
      {children}
      <meshStandardMaterial ref={ref} color="#0a0f18" emissive={color} emissiveIntensity={base}
        toneMapped={false} metalness={0.2} roughness={0.4} />
    </mesh>
  );
}

/* ------------------------------------------------------------------ 1. core reactor */
function Core({ color, activity, reduced }: StationProps) {
  const outer = useRef<THREE.Mesh>(null);
  const inner = useRef<THREE.Mesh>(null);
  const column = useRef<THREE.MeshBasicMaterial>(null);
  useFrame((_, delta) => {
    if (!reduced && activity.active) {
      const speed = 0.4 + activity.level * 1.4;
      if (outer.current) outer.current.rotation.z += delta * speed;
      if (inner.current) inner.current.rotation.z -= delta * speed * 1.3;
    }
    if (column.current) {
      const o = activity.active ? 0.18 + 0.3 * activity.level : 0.06;
      column.current.opacity += (o - column.current.opacity) * ease(delta, 3);
    }
  });
  return (
    <group>
      <mesh position={[0, 0.35, 0]} castShadow receiveShadow>
        <cylinderGeometry args={[0.55, 0.75, 0.55, 6]} />
        <meshStandardMaterial {...DARK} />
      </mesh>
      <mesh position={[0, 0.66, 0]}>
        <cylinderGeometry args={[0.42, 0.5, 0.08, 24]} />
        <meshStandardMaterial {...PANEL} />
      </mesh>
      <group position={[0, 1.45, 0]}>
        <Glow color={color} activity={activity} base={1.6} boost={2.5}>
          <icosahedronGeometry args={[0.24, 3]} />
        </Glow>
        <mesh ref={outer} rotation={[Math.PI / 2.4, 0, 0]}>
          <torusGeometry args={[0.52, 0.018, 12, 96]} />
          <meshStandardMaterial color="#9fb3cf" metalness={1} roughness={0.2} />
        </mesh>
        <mesh ref={inner} rotation={[Math.PI / 1.7, 0.4, 0]}>
          <torusGeometry args={[0.4, 0.012, 12, 96]} />
          <meshBasicMaterial color={color} toneMapped={false} />
        </mesh>
      </group>
      <mesh position={[0, 1.5, 0]}>
        <cylinderGeometry args={[0.07, 0.16, 2.0, 24, 1, true]} />
        <meshBasicMaterial ref={column} color={color} transparent opacity={0.06}
          toneMapped={false} depthWrite={false} blending={THREE.AdditiveBlending}
          side={THREE.DoubleSide} />
      </mesh>
    </group>
  );
}

/* ------------------------------------------------------------------ 2. scanner */
const SWEEP_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uOn;
varying vec2 vUv;
void main() {
  vec2 c = vUv - 0.5;
  float r = length(c) * 2.0;
  float ang = atan(c.y, c.x);
  float trail = smoothstep(-1.1, 0.0, ang) * step(ang, 0.0);
  float a = trail * smoothstep(1.0, 0.2, r) * step(0.12, r) * uOn * 0.55;
  gl_FragColor = vec4(uColor, a);
}`;

function Scanner({ color, activity, reduced, highlight }: StationProps) {
  const sweep = useRef<THREE.Mesh>(null);
  const dish = useRef<THREE.Group>(null);
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: HOLO_VERT, fragmentShader: SWEEP_FRAG, transparent: true, depthWrite: false,
    blending: THREE.AdditiveBlending,
    uniforms: { uColor: { value: new THREE.Color(color) }, uOn: { value: 0 } },
  }), [color]);
  useEffect(() => () => material.dispose(), [material]);
  useFrame((_, delta) => {
    const m = sweep.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    u.uOn!.value += ((activity.active ? 1 : 0) - u.uOn!.value) * ease(delta, 3);
    if (!reduced && activity.active) {
      if (sweep.current) sweep.current.rotation.z += delta * (1 + activity.level * 1.5);
      if (dish.current) dish.current.rotation.y = Math.sin(performance.now() / 1400) * 0.5;
    }
  });
  return (
    <group>
      <mesh position={[0, 0.42, 0]} castShadow receiveShadow>
        <cylinderGeometry args={[0.36, 0.55, 0.84, 8]} />
        <meshStandardMaterial {...DARK} />
      </mesh>
      <mesh position={[0, 0.9, 0]}>
        <cylinderGeometry args={[0.05, 0.07, 0.2, 12]} />
        <meshStandardMaterial {...PANEL} />
      </mesh>
      {/* tracking dish: a bowl tilted toward the fleet, with a lit rim and feed horn */}
      <group ref={dish} position={[0, 1.05, 0]}>
        <group rotation={[0.55, 0, 0]}>
          <mesh position={[0, 0.42, 0]}>
            <sphereGeometry args={[0.5, 40, 12, 0, Math.PI * 2, Math.PI * 0.72, Math.PI * 0.28]} />
            <meshStandardMaterial color="#b8c6d8" metalness={0.55} roughness={0.3}
              side={THREE.DoubleSide} />
          </mesh>
          <mesh position={[0, 0.098, 0]} rotation={[Math.PI / 2, 0, 0]}>
            <torusGeometry args={[0.32, 0.014, 8, 64]} />
            <meshBasicMaterial color={color} toneMapped={false} />
          </mesh>
          <mesh position={[0, 0.25, 0]}>
            <cylinderGeometry args={[0.012, 0.012, 0.32, 8]} />
            <meshStandardMaterial {...PANEL} />
          </mesh>
          <group position={[0, 0.42, 0]}>
            <Glow color={color} activity={activity}>
              <sphereGeometry args={[0.04, 16, 12]} />
            </Glow>
          </group>
        </group>
      </group>
      <mesh ref={sweep} position={[0, 0.02, 0]} rotation={[-Math.PI / 2, 0, 0]}
        material={material}>
        <planeGeometry args={[3, 3]} />
      </mesh>
      <HoloScreen color={color} activity={activity} highlight={highlight} reduced={reduced}
        position={[0, 1.95, 0.25]} />
    </group>
  );
}

/* ------------------------------------------------------------------ 3. repair forge */
function Forge({ color, activity, reduced, highlight }: StationProps) {
  const shoulder = useRef<THREE.Group>(null);
  const elbow = useRef<THREE.Group>(null);
  const sparks = useRef<THREE.Points>(null);
  const sparkGeo = useMemo(() => {
    const g = new THREE.BufferGeometry();
    const p = new Float32Array(60 * 3);
    for (let i = 0; i < 60; i++) {
      const a = (i * 2.399) % (Math.PI * 2);
      const r = 0.05 + ((i * 7) % 11) / 40;
      p[i * 3] = Math.cos(a) * r;
      p[i * 3 + 1] = ((i * 5) % 13) / 40;
      p[i * 3 + 2] = Math.sin(a) * r;
    }
    g.setAttribute("position", new THREE.BufferAttribute(p, 3));
    return g;
  }, []);
  useEffect(() => () => sparkGeo.dispose(), [sparkGeo]);
  useFrame(({ clock }, delta) => {
    const t = clock.elapsedTime;
    const on = !reduced && activity.active;
    if (shoulder.current) {
      const goal = on ? -0.5 + Math.sin(t * 2.2) * 0.25 : -0.2;
      shoulder.current.rotation.z += (goal - shoulder.current.rotation.z) * ease(delta, 4);
    }
    if (elbow.current) {
      const goal = on ? 1.3 + Math.sin(t * 4.4) * 0.2 : 0.9;
      elbow.current.rotation.z += (goal - elbow.current.rotation.z) * ease(delta, 4);
    }
    if (sparks.current) {
      sparks.current.visible = on;
      if (on) {
        sparks.current.rotation.y = t * 3;
        sparks.current.scale.setScalar(0.6 + (Math.sin(t * 17) * 0.5 + 0.5) * 0.6);
      }
    }
  });
  return (
    <group>
      <RoundedBox args={[1.3, 0.72, 0.7]} radius={0.06} smoothness={3} position={[0, 0.36, 0]}
        castShadow receiveShadow>
        <meshStandardMaterial {...DARK} />
      </RoundedBox>
      <RoundedBox args={[1.1, 0.05, 0.55]} radius={0.02} smoothness={2} position={[0, 0.745, 0]}>
        <meshStandardMaterial {...PANEL} />
      </RoundedBox>
      <group position={[0.15, 0.79, 0]}>
        <Glow color={color} activity={activity} base={0.9} boost={3}>
          <boxGeometry args={[0.3, 0.03, 0.22]} />
        </Glow>
      </group>
      {/* articulated repair arm */}
      <group position={[-0.5, 0.77, 0]}>
        <mesh castShadow>
          <cylinderGeometry args={[0.09, 0.11, 0.1, 16]} />
          <meshStandardMaterial color="#9fb3cf" metalness={1} roughness={0.25} />
        </mesh>
        <group ref={shoulder} rotation={[0, 0, -0.2]}>
          <mesh position={[0.22, 0.05, 0]} castShadow>
            <boxGeometry args={[0.44, 0.07, 0.08]} />
            <meshStandardMaterial color="#c7d2e2" metalness={0.7} roughness={0.3} />
          </mesh>
          <group ref={elbow} position={[0.44, 0.05, 0]} rotation={[0, 0, 0.9]}>
            <mesh position={[0.17, 0, 0]} castShadow>
              <boxGeometry args={[0.34, 0.05, 0.06]} />
              <meshStandardMaterial color="#c7d2e2" metalness={0.7} roughness={0.3} />
            </mesh>
            <group position={[0.34, 0, 0]}>
              <Glow color={ALERT} activity={activity} base={1} boost={3}>
                <coneGeometry args={[0.03, 0.08, 12]} />
              </Glow>
              <points ref={sparks} geometry={sparkGeo} visible={false}>
                <pointsMaterial color="#fcd34d" size={0.025} toneMapped={false} transparent
                  depthWrite={false} blending={THREE.AdditiveBlending} />
              </points>
            </group>
          </group>
        </group>
      </group>
      <HoloScreen color={color} activity={activity} highlight={highlight} reduced={reduced}
        position={[0, 1.65, 0.3]} />
    </group>
  );
}

/* ------------------------------------------------------------------ 4. merge gate */
const PORTAL_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uTime;
uniform float uOn;
varying vec2 vUv;
void main() {
  float lines = smoothstep(0.85, 1.0, fract(vUv.y * 10.0 - uTime * 0.6));
  float side = smoothstep(0.0, 0.25, vUv.x) * smoothstep(1.0, 0.75, vUv.x);
  float a = side * (0.08 + 0.2 * uOn + lines * (0.1 + 0.35 * uOn));
  gl_FragColor = vec4(uColor, a);
}`;

function Gate({ color, activity, reduced, pending }: StationProps & { pending: number }) {
  const material = useMemo(() => new THREE.ShaderMaterial({
    vertexShader: HOLO_VERT, fragmentShader: PORTAL_FRAG, transparent: true, depthWrite: false,
    blending: THREE.AdditiveBlending, side: THREE.DoubleSide,
    uniforms: { uColor: { value: new THREE.Color(color) }, uTime: { value: 0 },
      uOn: { value: 0 } },
  }), [color]);
  useEffect(() => () => material.dispose(), [material]);
  const goal = useMemo(() => new THREE.Color(), []);
  const time = useRef(0);
  const portal = useRef<THREE.Mesh>(null);
  useFrame((_, delta) => {
    const m = portal.current?.material as THREE.ShaderMaterial | undefined;
    if (!m) return;
    const u = m.uniforms;
    if (!reduced && activity.active) time.current += delta;
    u.uTime!.value = time.current;
    u.uOn!.value += ((activity.active ? 1 : 0) - u.uOn!.value) * ease(delta, 3);
    (u.uColor!.value as THREE.Color).lerp(goal.set(activity.alert ? ALERT : color),
      ease(delta, 3));
  });
  const tokens = Math.min(5, pending);
  return (
    <group>
      {[-0.7, 0.7].map((x) => (
        <RoundedBox key={x} args={[0.24, 2.3, 0.3]} radius={0.05} smoothness={3}
          position={[x, 1.15, 0]} castShadow receiveShadow>
          <meshStandardMaterial {...DARK} />
        </RoundedBox>
      ))}
      <RoundedBox args={[1.75, 0.24, 0.34]} radius={0.06} smoothness={3} position={[0, 2.38, 0]}
        castShadow>
        <meshStandardMaterial {...PANEL} />
      </RoundedBox>
      <mesh ref={portal} position={[0, 1.15, 0]} material={material}>
        <planeGeometry args={[1.16, 2.2]} />
      </mesh>
      {/* one lit token per approval waiting (up to five), unlit sockets otherwise */}
      {[0, 1, 2, 3, 4].map((i) => (
        <mesh key={i} position={[-0.4 + i * 0.2, 2.38, 0.18]}>
          <sphereGeometry args={[0.035, 16, 12]} />
          <meshBasicMaterial color={i < tokens ? ALERT : "#1e293b"} toneMapped={false} />
        </mesh>
      ))}
    </group>
  );
}

/* ------------------------------------------------------------------ 5. project lab */
function Lab({ color, activity, reduced, highlight }: StationProps) {
  const model = useRef<THREE.Group>(null);
  const beam = useRef<THREE.MeshBasicMaterial>(null);
  useFrame((_, delta) => {
    if (model.current && !reduced && activity.active) {
      model.current.rotation.y += delta * (0.5 + activity.level);
      model.current.rotation.x += delta * 0.2;
    }
    if (beam.current) {
      const o = activity.active ? 0.22 : 0.05;
      beam.current.opacity += (o - beam.current.opacity) * ease(delta, 3);
    }
  });
  return (
    <group>
      <mesh position={[0, 0.42, 0]} castShadow receiveShadow>
        <cylinderGeometry args={[0.14, 0.3, 0.84, 16]} />
        <meshStandardMaterial {...DARK} />
      </mesh>
      <mesh position={[0, 0.86, 0]} castShadow receiveShadow>
        <cylinderGeometry args={[0.72, 0.68, 0.06, 48]} />
        <meshStandardMaterial {...PANEL} />
      </mesh>
      <mesh position={[0, 0.895, 0]} rotation={[-Math.PI / 2, 0, 0]}>
        <ringGeometry args={[0.5, 0.56, 48]} />
        <meshBasicMaterial color={color} toneMapped={false} transparent opacity={0.6} />
      </mesh>
      <mesh position={[0, 1.2, 0]}>
        <coneGeometry args={[0.5, 0.62, 32, 1, true]} />
        <meshBasicMaterial ref={beam} color={color} transparent opacity={0.05}
          toneMapped={false} depthWrite={false} blending={THREE.AdditiveBlending}
          side={THREE.DoubleSide} />
      </mesh>
      <group ref={model} position={[0, 1.62, 0]}>
        <mesh>
          <icosahedronGeometry args={[0.3, 1]} />
          <meshBasicMaterial color={color} wireframe toneMapped={false} transparent
            opacity={0.85} />
        </mesh>
        <Glow color={color} activity={activity} base={0.8} boost={2}>
          <octahedronGeometry args={[0.1, 0]} />
        </Glow>
      </group>
      <HoloScreen color={color} activity={activity} highlight={highlight} reduced={reduced}
        position={[0, 1.95, 0.75]} size={[1.1, 0.5]} />
    </group>
  );
}

/* ------------------------------------------------------------------ 6. audit vault */
function Vault({ color, activity, reduced }: StationProps) {
  const lock = useRef<THREE.Mesh>(null);
  useFrame((_, delta) => {
    if (lock.current && !reduced && activity.active) lock.current.rotation.z += delta * 0.8;
  });
  return (
    <group>
      {/* stacked, hash-chained blocks */}
      {[0, 1, 2, 3].map((i) => (
        <group key={i} position={[0, 0.2 + i * 0.4, 0]} rotation={[0, i * 0.26, 0]}>
          <mesh castShadow receiveShadow>
            <cylinderGeometry args={[0.48 - i * 0.04, 0.5 - i * 0.04, 0.32, 6]} />
            <meshStandardMaterial {...(i % 2 ? PANEL : DARK)} />
          </mesh>
          <group position={[0, 0.18, 0]}>
            <Glow color={color} activity={activity} base={0.7} boost={2}>
              <cylinderGeometry args={[0.36 - i * 0.04, 0.36 - i * 0.04, 0.04, 6]} />
            </Glow>
          </group>
        </group>
      ))}
      <mesh ref={lock} position={[0, 1.0, 0]} rotation={[Math.PI / 2, 0, 0]}>
        <torusGeometry args={[0.72, 0.014, 8, 6]} />
        <meshBasicMaterial color={activity.alert ? STOP : color} toneMapped={false}
          transparent opacity={0.7} />
      </mesh>
    </group>
  );
}

/* ------------------------------------------------------------------ station wrapper */
interface StationProps {
  color: string;
  activity: StationActivity;
  reduced: boolean;
  highlight: boolean;
}

export function StationModel({ station, activity, focus, hovered, reduced, pending, onHover,
  onSelect }: {
  station: Station;
  activity: StationActivity;
  focus: boolean;
  hovered: boolean;
  reduced: boolean;
  pending: number;
  onHover: (s: Station | null) => void;
  onSelect: (s: Station) => void;
}) {
  const s = STATIONS[station];
  const toCenter = Math.atan2(-s.position[0], -s.position[2]);
  const highlight = focus || hovered;
  const props: StationProps = { color: s.color, activity, reduced, highlight };
  const lift = useRef<THREE.Group>(null);
  useFrame((_, delta) => {
    if (!lift.current) return;
    const goal = hovered && !reduced ? 0.04 : 0;
    lift.current.position.y += (goal - lift.current.position.y) * ease(delta, 8);
  });
  const over = (e: ThreeEvent<PointerEvent>) => { e.stopPropagation(); onHover(station); };
  const out = (e: ThreeEvent<PointerEvent>) => { e.stopPropagation(); onHover(null); };
  const click = (e: ThreeEvent<MouseEvent>) => { e.stopPropagation(); onSelect(station); };
  return (
    <group position={s.position} rotation={[0, station === "core" ? 0 : toCenter, 0]}
      name={`station-${station}`}>
      <group ref={lift}>
        {station === "core" && <Core {...props} />}
        {station === "scanner" && <Scanner {...props} />}
        {station === "forge" && <Forge {...props} />}
        {station === "review" && <Gate {...props} pending={pending} />}
        {station === "lab" && <Lab {...props} />}
        {station === "vault" && <Vault {...props} />}
      </group>
      <StatusRing color={s.color} activity={activity} highlight={highlight}
        radius={station === "core" ? 1.05 : 0.95} />
      {/* invisible hit volume: the whole station is one click target */}
      <mesh visible={false} position={[0, 1.2, 0]} onPointerOver={over} onPointerOut={out}
        onClick={click}>
        <cylinderGeometry args={[1, 1, 2.6, 12]} />
      </mesh>
    </group>
  );
}
