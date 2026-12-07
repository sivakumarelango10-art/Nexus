/** Adaptive quality tiers with hysteresis (MOTION_VFX_STANDARD §5): step down after 2 s below
 *  budget, step up only after 10 s holding it, so the tier never flickers. Pure + unit tested.
 *
 *  Frame time is measured with requestAnimationFrame, which vsync caps at the display's refresh
 *  interval: a 60 Hz screen reports ~16.7 ms however fast the GPU is. "Holding the budget" is
 *  therefore the signal to try the next tier (as drei's PerformanceMonitor does). A tier that
 *  was tried this way and could not hold its budget is never tried again in this session
 *  (`ceiling`), so there is no oscillation; a stall in the starting tier (shader compile, model
 *  load) does not set a ceiling. */
export type Tier = "low" | "medium" | "high";
export const TIERS: Tier[] = ["low", "medium", "high"];

export const TIER_SETTINGS: Record<Tier, { dpr: number; bloom: boolean; particles: number;
  shadows: boolean; frameBudgetMs: number }> = {
  low: { dpr: 1, bloom: false, particles: 0, shadows: false, frameBudgetMs: 33 },
  medium: { dpr: 1.25, bloom: true, particles: 600, shadows: false, frameBudgetMs: 16.7 },
  high: { dpr: 1.5, bloom: true, particles: 1500, shadows: true, frameBudgetMs: 16.7 },
};

export interface TierState {
  tier: Tier;
  belowSince: number | null;
  aboveSince: number | null;
  /** highest tier still allowed: lowered when a tried tier could not hold its budget */
  ceiling?: Tier;
  /** the current tier was entered by stepping up (a trial) */
  trial?: boolean;
}

export const DOWN_AFTER_MS = 2000;
export const UP_AFTER_MS = 10_000;

export function nextTier(s: TierState, frameMs: number, now: number): TierState {
  const budget = TIER_SETTINGS[s.tier].frameBudgetMs;
  const index = TIERS.indexOf(s.tier);
  if (frameMs > budget * 1.15) {
    const belowSince = s.belowSince ?? now;
    if (now - belowSince >= DOWN_AFTER_MS && index > 0) {
      const lower = TIERS[index - 1] as Tier;
      return { tier: lower, belowSince: null, aboveSince: null, trial: false,
        ceiling: s.trial ? lower : s.ceiling };
    }
    return { ...s, belowSince, aboveSince: null };
  }
  if (frameMs <= budget * 1.05) {
    const aboveSince = s.aboveSince ?? now;
    const ceiling = TIERS.indexOf(s.ceiling ?? "high");
    if (now - aboveSince >= UP_AFTER_MS && index < ceiling) {
      return { ...s, tier: TIERS[index + 1] as Tier, belowSince: null, aboveSince: null,
        trial: true };
    }
    return { ...s, aboveSince, belowSince: null };
  }
  return { ...s, belowSince: null, aboveSince: null };
}
