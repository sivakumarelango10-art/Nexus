import { describe, expect, it } from "vitest";
import {
  clock12, duration, fullIst, istMinuteOfDay, istParts, nextIstTime, parseApiTime,
  parseCycleTime, relative, stamp,
} from "@/lib/time";

const at = (iso: string) => Date.parse(iso);

describe("IST, 12-hour", () => {
  it("converts UTC to IST (+05:30, no daylight saving)", () => {
    const p = istParts(at("2026-12-08T20:30:00Z"));
    expect([p.year, p.month + 1, p.day, p.hour, p.minute]).toEqual([2026, 12, 9, 2, 0]);
    const june = istParts(at("2026-06-08T20:30:00Z"));
    expect([june.hour, june.minute]).toEqual([2, 0]);
  });

  it("reads zone-less API times as UTC", () => {
    expect(parseApiTime("2026-12-08T20:30:00")).toBe(at("2026-12-08T20:30:00Z"));
    expect(parseApiTime("2026-12-09T02:00:00+05:30")).toBe(at("2026-12-08T20:30:00Z"));
    expect(Number.isNaN(parseApiTime(null))).toBe(true);
  });

  it("uses a 12-hour clock with AM/PM", () => {
    expect(clock12({ hour: 0, minute: 5, second: 0 })).toBe("12:05 AM");
    expect(clock12({ hour: 12, minute: 0, second: 0 })).toBe("12:00 PM");
    expect(clock12({ hour: 14, minute: 7, second: 9 }, true)).toBe("2:07:09 PM");
  });

  it("stamps relative to today in IST", () => {
    const now = at("2026-12-09T04:30:00Z"); // 10:00 AM IST, 9 Dec
    expect(stamp(at("2026-12-09T04:11:00Z"), now)).toBe("9:41 AM");
    expect(stamp(at("2026-12-08T20:37:00Z"), now)).toBe("2:07 AM"); // 9 Dec 2:07 AM IST
    expect(stamp(at("2026-12-08T10:00:00Z"), now)).toBe("Yesterday 3:30 PM");
    expect(stamp(at("2026-12-09T20:30:00Z"), now)).toBe("Tomorrow 2:00 AM");
    expect(stamp(at("2026-12-01T06:30:00Z"), now)).toBe("1 Dec 12:00 PM");
    expect(stamp(at("2025-12-01T06:30:00Z"), now)).toBe("1 Dec 2025 12:00 PM");
    expect(fullIst(at("2026-12-08T20:30:00Z"))).toBe("Wed 9 Dec 2026, 2:00 AM IST");
  });

  it("finds the next 02:00 IST and formats the wait", () => {
    const now = at("2026-12-09T04:30:00Z"); // 10:00 AM IST
    expect(nextIstTime(now, parseCycleTime("02:00"))).toBe(at("2026-12-09T20:30:00Z"));
    const justBefore = at("2026-12-08T20:29:00Z"); // 1:59 AM IST
    expect(nextIstTime(justBefore, { hour: 2, minute: 0 })).toBe(at("2026-12-08T20:30:00Z"));
    expect(duration(16 * 3600_000 + 4 * 60_000)).toBe("16 h 4 min");
    expect(relative(now + 90 * 60_000, now)).toBe("in 1 h 30 min");
    expect(relative(now - 3 * 60_000, now)).toBe("3 min ago");
    expect(parseCycleTime("bad")).toEqual({ hour: 0, minute: 10 });
    expect(istMinuteOfDay(at("2026-12-08T20:30:00Z"))).toBe(120);
  });
});
