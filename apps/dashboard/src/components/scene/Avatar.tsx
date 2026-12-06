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

/** Moves the avatar to the station where the real work is happening. */
function useLocomotion(target: THREE.Vector3, reduced: boolean) {
  const group = useRef<THREE.Group>(null);
  const moving = useRef(0);
  useFrame((_, delta) => {
    const g = group.current;
    if (!g) return;
    const dist = g.position.distanceTo(target);
    if (reduced || dist < 0.002) {
      g.position.copy(target);
      moving.current = 0;
    } else {
      g.position.lerp(target, 1 - Math.exp(-delta * 2.4));
      moving.current = Math.min(1, dist);
    }
    const dx = target.x - g.position.x;
    const dz = target.z - g.position.z;
    if (!reduced && Math.hypot(dx, dz) > 0.05) {
      const heading = Math.atan2(dx, dz);
      g.rotation.y += (heading - g.rotation.y) * (1 - Math.exp(-delta * 6));
    } else {
      g.rotation.y += (0 - g.rotation.y) * (1 - Math.exp(-delta * 3));
    }
  });
  return { group, moving };
}

export function ProceduralAvatar({ state, target, reduced }: {
  state: AgentState; target: THREE.Vector3; reduced: boolean;
}) {
  const { group, moving } = useLocomotion(target, reduced);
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

/** Licensed GLB slot: public/models/avatar.glb. Clips named after states cross-fade (400 ms). */
export function GlbAvatar({ url, state, target, reduced }: {
  url: string; state: AgentState; target: THREE.Vector3; reduced: boolean;
}) {
  const { group } = useLocomotion(target, reduced);
  const { scene, animations } = useGLTF(url);
  const { actions, names } = useAnimations(animations, group);
  const current = useRef<string | null>(null);
  useEffect(() => {
    const wanted = names.find((n) => n.toLowerCase().includes(state)) ??
      names.find((n) => /idle/i.test(n)) ?? names[0];
    if (!wanted || wanted === current.current) return;
    const next = actions[wanted];
    const prev = current.current ? actions[current.current] : null;
    next?.reset().play();
    if (prev && next) prev.crossFadeTo(next, reduced ? 0.15 : 0.4, false);
    current.current = wanted;
  }, [state, actions, names, reduced]);
  return <group ref={group}><primitive object={scene} /></group>;
}
