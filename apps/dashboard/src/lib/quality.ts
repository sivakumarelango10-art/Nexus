/** Adaptive quality tiers with hysteresis (MOTION_VFX_STANDARD §5): step down after 2 s below
 *  budget, step up only after 10 s above it, so the tier never flickers. Pure + unit tested. */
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
}

export const DOWN_AFTER_MS = 2000;
export const UP_AFTER_MS = 10_000;

export function nextTier(s: TierState, frameMs: number, now: number): TierState {
  const budget = TIER_SETTINGS[s.tier].frameBudgetMs;
  const index = TIERS.indexOf(s.tier);
  if (frameMs > budget * 1.15) {
    const belowSince = s.belowSince ?? now;
    if (now - belowSince >= DOWN_AFTER_MS && index > 0) {
      return { tier: TIERS[index - 1] as Tier, belowSince: null, aboveSince: null };
    }
    return { ...s, belowSince, aboveSince: null };
  }
  if (frameMs < budget * 0.7) {
    const aboveSince = s.aboveSince ?? now;
    if (now - aboveSince >= UP_AFTER_MS && index < TIERS.length - 1) {
      return { tier: TIERS[index + 1] as Tier, belowSince: null, aboveSince: null };
    }
    return { ...s, aboveSince, belowSince: null };
  }
  return { ...s, belowSince: null, aboveSince: null };
}
