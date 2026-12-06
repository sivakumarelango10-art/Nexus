/** Motion tokens — docs/MOTION_VFX_STANDARD.md §2. The only timings/curves used in the UI. */
export const ease = {
  standard: [0.2, 0, 0, 1] as const,
  panel: [0.3, 0, 0, 1] as const,
  emphasis: [0.05, 0.7, 0.1, 1] as const,
  exit: [0.3, 0, 1, 1] as const,
};

export const duration = {
  instant: 0.08,
  quick: 0.16,
  standard: 0.28,
  emphasis: 0.45,
  cinematic: 1.2,
  reduced: 0.15,
} as const;

/** Exits are 0.75 × the entry duration. */
export const exitDuration = (entry: number) => entry * 0.75;

/** 30 ms per item, capped at 8 items: later items appear together. */
export const stagger = (index: number) => Math.min(index, 8) * 0.03;

export const cinematicSpring = { stiffness: 120, damping: 22, mass: 1 } as const;
