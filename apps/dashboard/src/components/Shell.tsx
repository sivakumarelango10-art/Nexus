"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { control } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive, type LiveSnapshot } from "@/lib/live";
import { badgeText } from "@/lib/notifications";
import { relative } from "@/lib/time";
import { IstClock } from "./IstClock";
import { Stage } from "./scene/Stage";

type Icon = "overview" | "chat" | "alerts" | "repos" | "tasks" | "agents" | "memory" | "autonomy"
  | "projects" | "integrations" | "security";

/** 18 px line glyphs, drawn on a 24-unit grid; decorative (the link text names the page). */
const GLYPHS: Record<Icon, ReactNode> = {
  overview: <><circle cx="12" cy="12" r="8" /><path d="M12 12V7M12 12l3.5 2" /></>,
  chat: <><path d="M5 5.5h14v10h-8l-4 3.5v-3.5H5z" /><path d="M8.5 9h7M8.5 12h4.5" /></>,
  alerts: <><path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15z" /><path d="M10 20.5h4" /></>,
  repos: <><path d="M5 5.5h9l5 5v8H5z" /><path d="M9 11h6M9 14.5h6" /></>,
  tasks: <><path d="M5 7h14M5 12h14M5 17h9" /><circle cx="18" cy="17" r="1.6" /></>,
  agents: <><circle cx="9" cy="9" r="3" /><circle cx="16.5" cy="10.5" r="2.3" />
    <path d="M3.5 19c.8-3.2 3-5 5.5-5s4.7 1.8 5.5 5M14.5 15.3c2.4-.5 4.7.9 5.5 3.7" /></>,
  memory: <><rect x="5" y="5" width="14" height="14" rx="3" /><path d="M9 9h6v6H9z" /></>,
  autonomy: <><path d="M12 3.5l7 3v5.5c0 4.2-3 7.4-7 8.5-4-1.1-7-4.3-7-8.5V6.5z" />
    <path d="M9 12l2 2 4-4" /></>,
  projects: <><path d="M12 4v16M4 12h16" /><circle cx="12" cy="12" r="8" /></>,
  integrations: <><path d="M9 7V4M15 7V4M7 7h10v4a5 5 0 0 1-10 0z" /><path d="M12 16v4" /></>,
  security: <><rect x="5.5" y="10.5" width="13" height="9" rx="2" /><path d="M8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5" /></>,
};

const NAV: { group: string; items: { href: string; label: string; icon: Icon }[] }[] = [
  { group: "Today", items: [
    { href: "/", label: "Overview", icon: "overview" },
    { href: "/chat", label: "Chat", icon: "chat" },
    { href: "/notifications", label: "Notifications", icon: "alerts" },
  ] },
  { group: "Work", items: [
    { href: "/repositories", label: "Repositories", icon: "repos" },
    { href: "/tasks", label: "Autonomous tasks", icon: "tasks" },
    { href: "/agents", label: "Agents", icon: "agents" },
    { href: "/projects", label: "Project creator", icon: "projects" },
  ] },
  { group: "Control", items: [
    { href: "/autonomy", label: "Autonomy & approvals", icon: "autonomy" },
    { href: "/memory", label: "Memory", icon: "memory" },
    { href: "/integrations", label: "Integrations", icon: "integrations" },
    { href: "/security", label: "Security & audit", icon: "security" },
  ] },
];

const CONNECTION_LABEL = { live: "Live", stale: "Stale", offline: "Backend offline",
  connecting: "Connecting" } as const;

/** One sentence for the most important thing right now, most urgent first. */
export function systemSummary(live: LiveSnapshot): { tone: string; text: string } {
  const s = live.state;
  if (live.connection === "offline") return { tone: "bad", text: "NEXUS API is not reachable" };
  if (!s) return { tone: "quiet", text: "Connecting to NEXUS…" };
  if (s.stop) return { tone: "bad", text: "Emergency stop is on: agents are paused" };
  const unread = s.notifications?.unread ?? 0;
  const highest = s.notifications?.highest;
  if (unread && (highest === "CRITICAL" || highest === "ERROR")) {
    return { tone: "bad", text: `${unread} ${unread === 1 ? "alert needs" : "alerts need"} your attention` };
  }
  const pending = s.autonomy?.pending_approvals ?? 0;
  if (pending) return { tone: "warn", text: `${pending} ${pending === 1 ? "action is" : "actions are"} waiting for approval` };
  if (unread) return { tone: "warn", text: `${unread} unread ${unread === 1 ? "notification" : "notifications"}` };
  if (live.connection === "stale") return { tone: "warn", text: "Live updates paused: showing the last data" };
  return { tone: "good", text: "All systems normal" };
}

export function Shell({ children, avatarUrl, avatarLiteUrl }: { children: ReactNode;
  avatarUrl: string | null; avatarLiteUrl: string | null }) {
  const pathname = usePathname();
  const live = useLive();
  const now = useNow();
  const [busy, setBusy] = useState(false);
  const [controlError, setControlError] = useState<string | null>(null);
  const agent = live.state?.agent.state ?? "idle";
  const stopped = live.state?.stop ?? false;
  const alerts = live.state?.notifications;
  const unread = alerts?.unread ?? 0;
  const pending = live.state?.autonomy?.pending_approvals ?? 0;
  const working = live.state?.agents?.running_tasks ?? 0;
  const summary = systemSummary(live);

  async function toggleStop() {
    setBusy(true);
    setControlError(null);
    try {
      await control(stopped ? "resume" : "stop");
    } catch {
      setControlError("Stop or resume did not go through: the NEXUS API did not answer.");
    } finally {
      setBusy(false);
    }
  }

  function badge(href: string) {
    if (href === "/autonomy") {
      return <span className="nav-badge num" data-severity={pending ? "WARNING" : undefined}
        data-empty={pending === 0 || undefined}
        aria-label={`${pending} waiting for approval`}>{badgeText(pending)}</span>;
    }
    if (href === "/agents") {
      return <span className="nav-badge num" data-empty={working === 0 || undefined}
        aria-label={`${working} agent task(s) running`}>{badgeText(working)}</span>;
    }
    if (href === "/notifications") {
      return <span className="nav-badge num" data-severity={unread ? alerts?.highest
        ?? undefined : undefined} data-empty={unread === 0 || undefined}
        aria-label={`${unread} unread`}>{badgeText(unread)}</span>;
    }
    return null;
  }

  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <nav className="sidebar" aria-label="Primary">
        <div className="brand">
          <svg className="brand-mark" viewBox="0 0 24 24" aria-hidden="true">
            <circle cx="12" cy="12" r="9" /><path d="M12 3v4M12 12l5-3" />
          </svg>
          <span>NEXUS</span>
        </div>
        {NAV.map((section) => (
          <div className="nav-group" key={section.group}>
            <p className="nav-group-label" id={`nav-${section.group}`}>{section.group}</p>
            <ul aria-labelledby={`nav-${section.group}`}>
              {section.items.map((item) => {
                const active = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
                return (
                  <li key={item.href}>
                    <Link href={item.href} aria-current={active ? "page" : undefined}
                      className={active ? "nav-link active" : "nav-link"}>
                      <svg className="nav-icon" viewBox="0 0 24 24" aria-hidden="true">
                        {GLYPHS[item.icon]}</svg>
                      <span className="nav-text">{item.label}</span>
                      {badge(item.href)}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
        <p className="sidebar-foot"><span className="fixed-text">
          {`Version ${live.state?.version ?? "—"}, runs on this PC`}</span></p>
      </nav>
      <div className="workspace">
        <header className="topbar">
          <div className="status-line" data-tone={summary.tone} aria-live="polite">
            <span className="status-mark" aria-hidden="true" />
            <span className="status-text">{summary.text}</span>
            <span className="agent-status" data-agent-state={agent}>
              <span className={`dot dot-${agent}`} aria-hidden="true" />
              <span className="agent-label">Agent <strong>{agent}</strong></span>
              <span className="agent-target">{live.state?.agent.target ?? ""}</span>
            </span>
          </div>
          <div className="topbar-right">
            <span className={`conn conn-${live.connection}`} data-connection={live.connection}>
              {`${CONNECTION_LABEL[live.connection]}${now && live.receivedAt
                ? `, updated ${relative(live.receivedAt, now)}` : ""}`}
            </span>
            <IstClock />
            <button type="button" className={stopped ? "btn btn-resume" : "btn btn-stop"}
              onClick={toggleStop} disabled={busy || !live.state} aria-pressed={stopped}>
              {stopped ? "Resume agent" : "Emergency stop"}
            </button>
            <span className="control-error" role="status">{controlError ?? ""}</span>
          </div>
        </header>
        <Stage avatarUrl={avatarUrl} avatarLiteUrl={avatarLiteUrl} agent={agent} pathname={pathname} state={live.state} />
        <main id="main" className="content">{children}</main>
      </div>
    </div>
  );
}
