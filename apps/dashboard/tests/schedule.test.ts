import { describe, expect, it } from "vitest";
import { contributionLine } from "@/components/ScheduleCard";
import { istDay } from "@/lib/time";
import type { ContributionDay } from "@/lib/types";

const day = (d: Partial<ContributionDay>) => ({ enabled: true, time: "00:10",
  days: [{ day: "2026-12-23", state: "pending", ...d } as ContributionDay] });

describe("today's contribution line", () => {
  it("uses the India calendar day, not the UTC one", () => {
    expect(istDay(Date.parse("2026-12-22T18:29:59Z"))).toBe("2026-12-22");
    expect(istDay(Date.parse("2026-12-22T18:30:00Z"))).toBe("2026-12-23");
  });

  it("counts what GitHub shows for the day", () => {
    const line = contributionLine(day({ state: "fulfilled", commits: 1, pull_requests: 2 }),
      "2026-12-23");
    expect(line).toEqual({ tone: "good", text: "Done for today",
      detail: "1 commit and 2 pull requests" });
  });

  it("says why nothing is there yet, and never reuses yesterday's record", () => {
    expect(contributionLine(day({ reason: "emergency stop is on" }), "2026-12-23"))
      .toMatchObject({ tone: "warn", detail: "emergency stop is on" });
    expect(contributionLine(day({ state: "waiting" }), "2026-12-23").text)
      .toBe("Waiting for the internet");
    expect(contributionLine(day({ state: "fulfilled" }), "2026-12-24").text)
      .toBe("Not checked yet today");
    expect(contributionLine({ enabled: false, time: "00:10", days: [] }, "2026-12-23").text)
      .toBe("The daily check is off");
  });
});
