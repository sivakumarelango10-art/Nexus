/** Indian Standard Time, 12-hour clock, for every time the dashboard shows.
 *
 *  IST is UTC+05:30 all year, so the conversion is fixed arithmetic: the same on the server and
 *  in any browser, whatever the viewer's own time zone, and identical between SSR and
 *  hydration. API timestamps without a zone are UTC (that is how the database stores them). */

export const IST_OFFSET_MS = 330 * 60_000;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

export interface IstParts {
  year: number; month: number; day: number; weekday: number;
  hour: number; minute: number; second: number;
}

/** Epoch milliseconds from an API time ("…Z", "…+05:30" or zone-less UTC); NaN if invalid. */
export function parseApiTime(iso: string | null | undefined): number {
  if (!iso) return Number.NaN;
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso);
  return Date.parse(zoned ? iso : `${iso}Z`);
}

export function istParts(ms: number): IstParts {
  const d = new Date(ms + IST_OFFSET_MS);
  return { year: d.getUTCFullYear(), month: d.getUTCMonth(), day: d.getUTCDate(),
    weekday: d.getUTCDay(), hour: d.getUTCHours(), minute: d.getUTCMinutes(),
    second: d.getUTCSeconds() };
}

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

/** "2:07 AM" (or "2:07:09 AM" with seconds). */
export function clock12(p: Pick<IstParts, "hour" | "minute" | "second">, seconds = false): string {
  const h = p.hour % 12 || 12;
  return `${h}:${pad(p.minute)}${seconds ? `:${pad(p.second)}` : ""} ${p.hour < 12 ? "AM" : "PM"}`;
}

/** Days between two IST calendar dates (b - a). */
function dayDiff(a: IstParts, b: IstParts): number {
  return Math.round((Date.UTC(b.year, b.month, b.day) - Date.UTC(a.year, a.month, a.day)) / 86_400_000);
}

/** Compact IST stamp relative to today: "9:41 AM", "Yesterday 2:07 AM", "8 Dec 2:07 AM",
 *  "Tomorrow 2:00 AM", or with the year when it differs. */
export function stamp(ms: number, now: number): string {
  if (Number.isNaN(ms)) return "—";
  const p = istParts(ms);
  const n = istParts(now);
  const diff = dayDiff(n, p);
  const t = clock12(p);
  if (diff === 0) return t;
  if (diff === -1) return `Yesterday ${t}`;
  if (diff === 1) return `Tomorrow ${t}`;
  return p.year === n.year ? `${p.day} ${MONTHS[p.month]} ${t}`
    : `${p.day} ${MONTHS[p.month]} ${p.year} ${t}`;
}

/** Full IST time for tooltips and screen readers: "Wed 9 Dec 2026, 2:00 AM IST". */
export function fullIst(ms: number): string {
  if (Number.isNaN(ms)) return "unknown time";
  const p = istParts(ms);
  return `${DAYS[p.weekday]} ${p.day} ${MONTHS[p.month]} ${p.year}, ${clock12(p)} IST`;
}

/** "Wed 9 Dec" for the clock's date line. */
export function shortDate(ms: number): string {
  const p = istParts(ms);
  return `${DAYS[p.weekday]} ${p.day} ${MONTHS[p.month]}`;
}

/** "3 min ago", "2 h ago", "in 16 h 4 min" … */
export function relative(ms: number, now: number): string {
  if (Number.isNaN(ms)) return "";
  const s = Math.round((ms - now) / 1000);
  const a = Math.abs(s);
  const text = a < 60 ? `${a} s` : a < 3600 ? `${Math.round(a / 60)} min`
    : a < 86_400 ? duration(a * 1000) : `${Math.round(a / 86_400)} d`;
  if (a === 0) return "just now";
  return s >= 0 ? `in ${text}` : `${text} ago`;
}

/** "16 h 4 min", "45 min", "30 s". */
export function duration(ms: number): string {
  const total = Math.max(0, Math.round(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  if (h > 0) return m ? `${h} h ${m} min` : `${h} h`;
  if (m > 0) return `${m} min`;
  return `${total} s`;
}

/** Parse the API's "HH:MM" (24-hour IST) cycle time; defaults to 00:10. */
export function parseCycleTime(text: string | null | undefined): { hour: number; minute: number } {
  const m = /^(\d{1,2}):(\d{2})$/.exec(text ?? "");
  if (!m) return { hour: 0, minute: 10 };
  return { hour: Number(m[1]) % 24, minute: Number(m[2]) % 60 };
}

/** The next occurrence (strictly after `now`) of an IST time of day. */
export function nextIstTime(now: number, at: { hour: number; minute: number }): number {
  const n = istParts(now);
  let t = Date.UTC(n.year, n.month, n.day, at.hour, at.minute) - IST_OFFSET_MS;
  if (t <= now) t += 86_400_000;
  return t;
}

/** The IST calendar day as "2026-12-23". */
export function istDay(ms: number): string {
  return new Date(ms + IST_OFFSET_MS).toISOString().slice(0, 10);
}

/** Minutes since IST midnight (0–1439.99) for placing a time on the day dial. */
export function istMinuteOfDay(ms: number): number {
  const p = istParts(ms);
  return p.hour * 60 + p.minute + p.second / 60;
}
