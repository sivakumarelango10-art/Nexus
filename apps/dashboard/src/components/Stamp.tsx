"use client";

import { useNow } from "@/lib/client-stores";
import { fullIst, parseApiTime, relative, stamp } from "@/lib/time";

/** An API time shown in IST, 12-hour ("9:41 AM", "Yesterday 2:07 AM"), with the full IST time
 *  and the age in its tooltip. Empty until hydrated, inside a fixed-width box (no layout shift). */
export function Stamp({ at, className = "ts" }: { at: string | null | undefined; className?: string }) {
  const now = useNow();
  const ms = parseApiTime(at);
  if (!at || Number.isNaN(ms)) return <span className={className}>—</span>;
  return (
    <time className={className} dateTime={new Date(ms).toISOString()}
      title={now ? `${fullIst(ms)} (${relative(ms, now)})` : fullIst(ms)}>
      {now ? stamp(ms, now) : ""}
    </time>
  );
}
