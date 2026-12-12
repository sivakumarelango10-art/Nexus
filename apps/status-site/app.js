// NEXUS public status page: renders /snapshot.json. Read-only; no request ever leaves this site.
// Every value is written with textContent, never as HTML.
"use strict";

const IST_MS = 5.5 * 3600 * 1000;
const STALE_MS = 2 * 3600 * 1000;
const $ = (id) => document.getElementById(id);
let snap = null;

function ist(ms) {
  const d = new Date(ms + IST_MS);
  return { y: d.getUTCFullYear(), mo: d.getUTCMonth(), d: d.getUTCDate(), wd: d.getUTCDay(),
           h: d.getUTCHours(), mi: d.getUTCMinutes(), s: d.getUTCSeconds() };
}
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const pad = (n) => String(n).padStart(2, "0");
function clock12(p, seconds) {
  const h = p.h % 12 || 12;
  return `${h}:${pad(p.mi)}${seconds ? ":" + pad(p.s) : ""} ${p.h < 12 ? "AM" : "PM"}`;
}
function dayKey(p) { return `${p.y}-${p.mo}-${p.d}`; }
/** "9:41 AM", "Yesterday 2:00 AM", "Tomorrow 2:00 AM", "8 Dec 2:00 AM" (all IST). */
function stamp(iso, nowMs) {
  if (!iso) return "—";
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "—";
  const p = ist(ms), n = ist(nowMs);
  const t = clock12(p, false);
  if (dayKey(p) === dayKey(n)) return t;
  if (dayKey(p) === dayKey(ist(nowMs - 86400000))) return `Yesterday ${t}`;
  if (dayKey(p) === dayKey(ist(nowMs + 86400000))) return `Tomorrow ${t}`;
  return `${p.d} ${MONTHS[p.mo]}${p.y !== n.y ? " " + p.y : ""} ${t}`;
}
function ago(ms) {
  const m = Math.round(ms / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h} h ${m % 60} min ago`;
  return `${Math.floor(h / 24)} days ago`;
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = String(text);
  return e;
}
function pill(value) {
  const tone = /succeeded|ok|good/.test(value) ? "good" : /fail|interrupted|bad|error/.test(value)
    ? "bad" : /warn|skipped|missed|waiting/.test(value) ? "warn" : "neutral";
  const p = el("span", `pill ${tone}`, value.replace(/_/g, " "));
  return p;
}

function tick() {
  const now = Date.now();
  const p = ist(now);
  $("clock-time").textContent = clock12(p, true);
  $("clock-date").textContent = `${DAYS[p.wd]} ${p.d} ${MONTHS[p.mo]}`;
  if (!snap) return;
  const age = now - Date.parse(snap.generated_at);
  const fresh = $("freshness");
  fresh.textContent = age > STALE_MS
    ? `Snapshot from ${stamp(snap.generated_at, now)} IST (${ago(age)}). The NEXUS PC has been off or offline since then, so newer data is not shown.`
    : `Snapshot from ${stamp(snap.generated_at, now)} IST, ${ago(age)}.`;
  fresh.dataset.stale = String(age > STALE_MS);
  const next = Date.parse(snap.cycle.next_run);
  let target = next;
  while (target < now) target += 86400000; // a stale snapshot: the cycle time still repeats daily
  $("next-run").textContent = stamp(new Date(target).toISOString(), now);
  const mins = Math.round((target - now) / 60000);
  $("next-in").textContent = `in ${Math.floor(mins / 60)} h ${mins % 60} min (every day at ${snap.cycle.time} IST)`;
}

function render(s) {
  const now = Date.now();
  const status = document.querySelector(".status");
  status.dataset.tone = s.status.tone;
  $("status-text").textContent = s.status.sentence;
  const last = s.cycle.recent[0];
  const lastRun = $("last-run");
  lastRun.replaceChildren();
  if (last) {
    lastRun.append(pill(last.status), el("span", "", ` ${last.trigger}, ${stamp(last.started_at, now)}`));
  } else lastRun.textContent = "No run yet";
  const due = s.cycle.needs_catch_up;
  $("catch-up").textContent = due.length
    ? due.map((m) => `${m.date}: ${m.kind}${m.waiting ? ", waiting" : ""} (try ${m.attempts})`).join("; ")
    : s.cycle.auto_recover ? "Nothing to catch up. Missed days are repeated automatically." : "Automatic catch-up is off.";
  const dc = s.daily_commit;
  $("daily-commit").textContent = !dc.enabled ? "Off"
    : { committed_by_nexus: "Made by NEXUS today", has_commits: "Done today",
        pending: `Checked from ${dc.after} IST` }[dc.today] || dc.today;

  const f = s.fleet;
  $("k-repos").textContent = f.repositories;
  $("k-repos-sub").textContent = `${f.public} public, ${f.private} private`;
  $("k-health").textContent = f.average_health ?? "—";
  const sev = s.findings.open_by_severity;
  const total = Object.values(sev).reduce((a, b) => a + b, 0);
  $("k-findings").textContent = total;
  $("k-findings-sub").textContent = ["critical", "high", "medium", "low"]
    .filter((k) => sev[k]).map((k) => `${sev[k]} ${k}`).join(", ");
  const j = s.jobs.last_24h;
  $("k-jobs").textContent = Object.values(j).reduce((a, b) => a + b, 0);
  $("k-jobs-sub").textContent = Object.entries(j).map(([k, v]) => `${v} ${k}`).join(", ");

  const tbody = $("repos");
  tbody.replaceChildren();
  const repos = [...s.repositories].sort((a, b) => (a.health ?? 999) - (b.health ?? 999));
  for (const r of repos) {
    const tr = el("tr");
    const name = el("td");
    if (r.url && !r.private) {
      const a = el("a", "", r.full_name);
      a.href = r.url; a.rel = "noopener noreferrer"; a.target = "_blank";
      name.append(a);
    } else name.textContent = r.full_name;
    tr.append(name, el("td", "", (r.category || "").replace(/_/g, " ")), el("td", "", r.language || "—"),
      el("td", "r num", r.health === null ? "—" : Math.round(r.health)), el("td", "r", stamp(r.last_scanned_at, now)));
    tbody.append(tr);
  }
  $("repos-note").textContent = s.detail === "full"
    ? `${f.repositories} repositories, ${f.scanned} scanned. Lowest health first.`
    : `${f.public} public repositories, lowest health first. ${f.private} private repositories are counted above but not named.`;

  const runs = $("runs");
  runs.replaceChildren();
  for (const c of s.cycle.recent.slice(0, 6)) {
    const li = el("li", "row");
    li.append(pill(c.status), el("span", "grow", `#${c.id} ${c.trigger}${c.slot ? ", for " + c.slot : ""}`),
      el("span", "muted", c.status === "skipped" ? "" : `${c.jobs_succeeded} ok${c.jobs_failed ? `, ${c.jobs_failed} failed` : ""}`),
      el("time", "ts", stamp(c.started_at, now)));
    runs.append(li);
  }
  const platform = $("platform");
  platform.replaceChildren();
  for (const c of s.platform) {
    const li = el("li", "row");
    li.append(pill(c.status), el("span", "grow", c.name), el("span", "muted", c.summary || ""));
    platform.append(li);
  }
  const a = s.alerts;
  $("alerts").textContent = a.unread
    ? `${a.unread} unread alert${a.unread === 1 ? "" : "s"}: ` + Object.entries(a.by_severity).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(", ") + "."
    : "No unread alerts.";
  $("detail-note").textContent = s.detail === "full" ? "" : "Private repositories and finding details are not published.";
  $("version").textContent = s.version;
  tick();
}

async function load() {
  try {
    const res = await fetch("/snapshot.json", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    snap = await res.json();
    render(snap);
  } catch (err) {
    $("status-text").textContent = "The snapshot could not be loaded.";
    document.querySelector(".status").dataset.tone = "bad";
    $("freshness").textContent = `Error: ${err.message}. Reload to try again.`;
  }
}

tick();
setInterval(tick, 1000);
load();
setInterval(load, 5 * 60 * 1000); // pick up a new publish without a reload
