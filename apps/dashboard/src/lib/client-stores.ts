"use client";

import { useSyncExternalStore } from "react";
import { detectWebGL, type GlSupport } from "./webgl";

const noop = () => () => {};

/** Wall clock that ticks every 5 s; null during SSR/hydration so markup always matches. */
let now = 0;
const clockListeners = new Set<() => void>();
let clockTimer: ReturnType<typeof setInterval> | null = null;
function subscribeClock(listener: () => void) {
  clockListeners.add(listener);
  if (!clockTimer) {
    now = Date.now();
    clockTimer = setInterval(() => {
      now = Date.now();
      clockListeners.forEach((l) => l());
    }, 5000);
  }
  return () => {
    clockListeners.delete(listener);
    if (clockListeners.size === 0 && clockTimer) {
      clearInterval(clockTimer);
      clockTimer = null;
    }
  };
}
function getNow(): number {
  if (!now) now = Date.now(); // cached: getSnapshot must return a stable value between ticks
  return now;
}
export function useNow(): number | null {
  return useSyncExternalStore(subscribeClock, getNow, () => null);
}

/** WebGL capability, probed once on the client. `?gl=off|force` overrides for tests. */
export type RenderMode = { mode: "2d" | "3d"; reason: string };
let cachedMode: RenderMode | null = null;
function readMode(): RenderMode {
  if (cachedMode) return cachedMode;
  const param = new URLSearchParams(window.location.search).get("gl");
  if (param === "off") {
    cachedMode = { mode: "2d", reason: "2D mode requested" };
  } else {
    const support: GlSupport = detectWebGL(param === "force");
    cachedMode = { mode: support.ok ? "3d" : "2d", reason: support.reason };
  }
  return cachedMode;
}
export function useRenderMode(): RenderMode | null {
  return useSyncExternalStore(noop, readMode, () => null);
}

/** Test-only fault injection key (see Panel). */
export function useFault(id: string): boolean {
  return useSyncExternalStore(noop, () => {
    try {
      return window.localStorage.getItem("nexus:fault") === id;
    } catch {
      return false;
    }
  }, () => false);
}

/** prefers-reduced-motion, hydration-safe: false on the server, re-rendered with the real
 *  value right after hydration, and live-updated if the OS setting changes. */
const REDUCED_QUERY = "(prefers-reduced-motion: reduce)";
function subscribeReduced(listener: () => void) {
  const mq = window.matchMedia(REDUCED_QUERY);
  mq.addEventListener("change", listener);
  return () => mq.removeEventListener("change", listener);
}
export function usePrefersReducedMotion(): boolean {
  return useSyncExternalStore(subscribeReduced,
    () => window.matchMedia(REDUCED_QUERY).matches, () => false);
}

/** Wall clock that ticks every second, aligned to the second boundary, for the live IST clock.
 *  null during SSR/hydration (the clock box is reserved, so nothing shifts when it appears). */
let second = 0;
const secondListeners = new Set<() => void>();
let secondTimer: ReturnType<typeof setTimeout> | null = null;
function tickSecond() {
  second = Date.now();
  secondListeners.forEach((l) => l());
  secondTimer = setTimeout(tickSecond, 1000 - (Date.now() % 1000) + 5);
}
function subscribeSecond(listener: () => void) {
  secondListeners.add(listener);
  if (!secondTimer) secondTimer = setTimeout(tickSecond, 1000 - (Date.now() % 1000) + 5);
  return () => {
    secondListeners.delete(listener);
    if (secondListeners.size === 0 && secondTimer) {
      clearTimeout(secondTimer);
      secondTimer = null;
    }
  };
}
function getSecond(): number {
  if (!second) second = Date.now();
  return second;
}
export function useSecond(): number | null {
  return useSyncExternalStore(subscribeSecond, getSecond, () => null);
}
