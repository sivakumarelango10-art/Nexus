"use client";

import { useAnimations, useGLTF } from "@react-three/drei";
import { useFrame } from "@react-three/fiber";
import { useEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import type { AgentState } from "@/lib/types";

const STATE_COLOR: Record<AgentState, string> = {
  idle: "#5eead4", working: "#5eead4", discovering: "#38bdf8", scanning: "#38bdf8",
  repairing: "#f59e0b", reviewing: "#a78bfa", creating: "#f472b6", stopped: "#ef4444",
  coordinating: "#5eead4",
};
const BUSY = new Set<AgentState>(["discovering", "scanning", "repairing", "reviewing",
  "creating", "working", "coordinating"]);

const WALK_SPEED = 1.4; // metres per second, a calm walk

/** Shortest signed angle from a to b. */
function turn(a: number, b: number): number {
  return Math.atan2(Math.sin(b - a), Math.cos(b - a));
}

/** Walks the avatar to the station where the real work is, at a constant pace, then turns to
 *  face `facing`. `speed` is 0..1 (drives the walk cycle); reduced motion teleports. */
function useLocomotion(target: THREE.Vector3, facing: THREE.Vector3, reduced: boolean) {
  const group = useRef<THREE.Group>(null);
  const moving = useRef(0);
  useFrame((_, delta) => {
    const g = group.current;
    if (!g) return;
    const dx = target.x - g.position.x;
    const dz = target.z - g.position.z;
    const dist = Math.hypot(dx, dz);
    if (reduced || dist < 0.01) {
      g.position.set(target.x, 0, target.z);
      moving.current = 0;
    } else {
      const v = Math.min(WALK_SPEED, dist * 2.2); // slows down over the last half metre
      const step = Math.min(dist, v * Math.min(delta, 0.1));
      g.position.x += (dx / dist) * step;
      g.position.z += (dz / dist) * step;
      moving.current = v / WALK_SPEED;
    }
    const walking = moving.current > 0.05;
    const heading = walking ? Math.atan2(dx, dz)
      : Math.atan2(facing.x - g.position.x, facing.z - g.position.z);
    const d = turn(g.rotation.y, heading);
    g.rotation.y += reduced ? d : d * (1 - Math.exp(-delta * (walking ? 8 : 4)));
  });
  return { group, moving };
}

export function ProceduralAvatar({ state, target, facing, reduced }: {
  state: AgentState; target: THREE.Vector3; facing: THREE.Vector3; reduced: boolean;
}) {
  const { group, moving } = useLocomotion(target, facing, reduced);
  const body = useRef<THREE.Group>(null);
  const halo = useRef<THREE.Mesh>(null);
  const armL = useRef<THREE.Mesh>(null);
  const armR = useRef<THREE.Mesh>(null);
  const accent = useMemo(() => new THREE.Color(STATE_COLOR[state]), [state]);
  const visor = useRef<THREE.MeshStandardMaterial>(null);

  useFrame(({ clock }, delta) => {
    const t = clock.elapsedTime;
    const busy = BUSY.has(state);
    if (visor.current) visor.current.emissive.lerp(accent, 1 - Math.exp(-delta * 4));
    if (reduced) return;
    if (body.current) body.current.position.y = 0.05 + Math.sin(t * 1.6) * 0.03;
    if (halo.current) halo.current.rotation.z += delta * (busy ? 1.6 : 0.4);
    const swing = moving.current > 0.05 ? Math.sin(t * 7) * 0.5 : busy ? Math.sin(t * 9) * 0.12 : 0;
    if (armL.current) armL.current.rotation.x = swing;
    if (armR.current) armR.current.rotation.x = busy && moving.current < 0.05 ? -0.9 + swing : -swing;
  });

  return (
    <group ref={group}>
      <group ref={body}>
        <mesh position={[0, 0.95, 0]} castShadow>
          <capsuleGeometry args={[0.26, 0.62, 8, 24]} />
          <meshStandardMaterial color="#9fb3cf" metalness={0.55} roughness={0.28} />
        </mesh>
        <mesh position={[0, 1.02, 0]} rotation={[Math.PI / 2, 0, 0]}>
          <torusGeometry args={[0.265, 0.012, 8, 48]} />
          <meshBasicMaterial color={accent} toneMapped={false} />
        </mesh>
        <mesh position={[0, 1.62, 0]} castShadow>
          <sphereGeometry args={[0.21, 32, 24]} />
          <meshStandardMaterial color="#c3d2e6" metalness={0.5} roughness={0.22} />
        </mesh>
        <mesh position={[0, 1.64, 0.15]}>
          <boxGeometry args={[0.26, 0.07, 0.1]} />
          <meshStandardMaterial ref={visor} color="#0b1220" emissive={accent}
            emissiveIntensity={2.2} toneMapped={false} />
        </mesh>
        <mesh ref={armL} position={[-0.36, 1.15, 0]} geometry={ARM}>
          <meshStandardMaterial color="#8ea3c1" metalness={0.55} roughness={0.3} />
        </mesh>
        <mesh ref={armR} position={[0.36, 1.15, 0]} geometry={ARM}>
          <meshStandardMaterial color="#8ea3c1" metalness={0.55} roughness={0.3} />
        </mesh>
        <mesh ref={halo} position={[0, 2.0, 0]} rotation={[Math.PI / 2, 0, 0]}>
          <torusGeometry args={[0.26, 0.012, 8, 64]} />
          <meshBasicMaterial color={accent} toneMapped={false} />
        </mesh>
      </group>
      <mesh position={[0, 0.02, 0]} rotation={[-Math.PI / 2, 0, 0]}>
        <circleGeometry args={[0.55, 48]} />
        <meshBasicMaterial color={accent} transparent opacity={0.18} toneMapped={false}
          depthWrite={false} />
      </mesh>
    </group>
  );
}

const ARM = (() => {
  const g = new THREE.CapsuleGeometry(0.07, 0.48, 6, 12);
  g.translate(0, -0.28, 0); // pivot at the shoulder
  return g;
})();

/** Agent state → clip in the Blender-built GLB (apps/dashboard/assets-src/avatar). */
export const STATE_CLIP: Record<AgentState, string> = {
  idle: "Idle", working: "Coordinating", discovering: "Discovering", scanning: "Scanning",
  repairing: "Repairing", reviewing: "Reviewing", creating: "Creating",
  coordinating: "Coordinating", stopped: "EmergencyStopped",
};

/** Rigged GLB avatar: clips cross-fade (400 ms, 150 ms with reduced motion); it walks between
 *  stations and its emissive trim ("Accent" material) takes the agent's state colour. */
export function GlbAvatar({ url, state, target, facing, reduced }: {
  url: string; state: AgentState; target: THREE.Vector3; facing: THREE.Vector3;
  reduced: boolean;
}) {
  const { group, moving } = useLocomotion(target, facing, reduced);
  const { scene, animations } = useGLTF(url);
  const { actions } = useAnimations(animations, group);
  const current = useRef<string | null>(null);
  const accent = useRef<THREE.MeshStandardMaterial[]>([]);
  const goal = useMemo(() => new THREE.Color(), []);

  useEffect(() => {
    const found: THREE.MeshStandardMaterial[] = [];
    scene.traverse((o) => {
      const mesh = o as THREE.Mesh;
      if (!mesh.isMesh) return;
      mesh.castShadow = true;
      mesh.frustumCulled = false; // skinned bounds do not follow the pose
      const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
      for (const m of mats) {
        if (m.name === "Accent" && m instanceof THREE.MeshStandardMaterial) found.push(m);
      }
    });
    accent.current = found;
  }, [scene]);

  useFrame((_, delta) => {
    const walking = moving.current > 0.12 && state !== "stopped";
    const wanted = walking ? "Walking" : STATE_CLIP[state];
    const next = actions[wanted] ?? actions.Idle;
    if (next && wanted !== current.current) {
      const prev = current.current ? actions[current.current] : null;
      next.reset().setEffectiveWeight(1).play();
      if (prev) prev.crossFadeTo(next, reduced ? 0.15 : 0.4, false);
      current.current = wanted;
    }
    // reduced motion: hold the pose
    next?.setEffectiveTimeScale(walking ? 0.55 + moving.current * 0.55 : reduced ? 0 : 1);
    goal.set(STATE_COLOR[state]);
    for (const m of accent.current) m.emissive.lerp(goal, 1 - Math.exp(-delta * 4));
  });

  return <group ref={group}><primitive object={scene} /></group>;
}
