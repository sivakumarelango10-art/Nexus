"use client";

import { useSecond } from "@/lib/client-stores";
import { clock12, istParts, shortDate } from "@/lib/time";

/** Live Indian Standard Time, updated every second. The box has a fixed size and the digits are
 *  tabular, so the ticking never moves anything around it. */
export function IstClock() {
  const now = useSecond();
  const p = now ? istParts(now) : null;
  return (
    <div className="ist-clock" data-mask="" role="timer" aria-live="off"
      aria-label={p ? `India time ${clock12(p)}, ${shortDate(now as number)}` : "India time"}>
      <span className="ist-time num">{p ? clock12(p, true) : ""}</span>
      {/* zone first: the date appears after hydration and must not push anything */}
      <span className="ist-date"><abbr className="ist-zone"
        title="Indian Standard Time, UTC+05:30">IST</abbr>{now ? shortDate(now) : ""}</span>
    </div>
  );
}
