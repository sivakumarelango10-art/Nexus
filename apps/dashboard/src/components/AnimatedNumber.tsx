"use client";

import { animate } from "motion/react";
import { useEffect, useRef } from "react";
import { duration, ease } from "@/lib/motion";
import { usePrefersReducedMotion } from "@/lib/client-stores";

/** Tweens between values (standard token). Fixed-width tabular digits: no layout shift. */
export function AnimatedNumber({ value, decimals = 0, suffix = "" }: {
  value: number | null | undefined;
  decimals?: number;
  suffix?: string;
}) {
  const ref = useRef<HTMLSpanElement>(null);
  const last = useRef<number | null>(null);
  const reduced = usePrefersReducedMotion();

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (value == null) {
      el.textContent = "—";
      last.current = null;
      return;
    }
    const from = last.current ?? value;
    last.current = value;
    if (reduced || from === value) {
      el.textContent = `${value.toFixed(decimals)}${suffix}`;
      return;
    }
    const controls = animate(from, value, {
      duration: duration.standard, ease: ease.standard,
      onUpdate: (v) => { el.textContent = `${v.toFixed(decimals)}${suffix}`; },
    });
    return () => controls.stop();
  }, [value, decimals, suffix, reduced]);

  return <span ref={ref} className="num">{value == null ? "—" : `${value.toFixed(decimals)}${suffix}`}</span>;
}
