"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, type ReactNode } from "react";
import { control, relativeTime } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import { badgeText } from "@/lib/notifications";
import { Stage } from "./scene/Stage";

const NAV = [
  { href: "/", label: "Overview" },
  { href: "/repositories", label: "Repositories" },
  { href: "/tasks", label: "Autonomous tasks" },
  { href: "/agents", label: "Agents" },
  { href: "/memory", label: "Memory" },
  { href: "/autonomy", label: "Autonomy & approvals" },
  { href: "/projects", label: "Project creator" },
  { href: "/integrations", label: "Integrations" },
  { href: "/security", label: "Security & audit" },
  { href: "/notifications", label: "Notifications" },
];

const CONNECTION_LABEL = { live: "Live", stale: "Stale", offline: "Backend offline",
  connecting: "Connecting" } as const;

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

  async function toggleStop() {
    setBusy(true);
    setControlError(null);
    try {
      await control(stopped ? "resume" : "stop");
    } catch {
      setControlError("control request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <nav className="sidebar" aria-label="Primary">
        <div className="brand"><span className="brand-mark" aria-hidden="true" />NEXUS AI</div>
        <ul>
          {NAV.map((item) => {
            const active = item.href === "/" ? pathname === "/" : pathname.startsWith(item.href);
            return (
              <li key={item.href}>
                <Link href={item.href} aria-current={active ? "page" : undefined}
                  className={active ? "nav-link active" : "nav-link"}>
                  {item.label}
                  {item.href === "/autonomy" ? (
                    <span className="nav-badge num" data-severity={pending ? "WARNING" : undefined}
                      data-empty={pending === 0 || undefined}
                      aria-label={`${pending} waiting for approval`}>{badgeText(pending)}</span>
                  ) : null}
                  {item.href === "/agents" ? (
                    <span className="nav-badge num" data-empty={working === 0 || undefined}
                      aria-label={`${working} agent task(s) running`}>{badgeText(working)}</span>
                  ) : null}
                  {item.href === "/notifications" ? (
                    <span className="nav-badge num" data-severity={unread ? alerts?.highest
                      ?? undefined : undefined} data-empty={unread === 0 || undefined}
                      aria-label={`${unread} unread`}>{badgeText(unread)}</span>
                  ) : null}
                </Link>
              </li>
            );
          })}
        </ul>
        <p className="sidebar-foot"><span className="fixed-text">
          {`v${live.state?.version ?? "—"} · local-first`}</span></p>
      </nav>
      <div className="workspace">
        <header className="topbar">
          <div className="agent-status" data-agent-state={agent} aria-live="polite">
            <span className={`dot dot-${agent}`} aria-hidden="true" />
            <span className="agent-label">Agent: <strong>{agent}</strong></span>
            <span className="agent-target">{live.state?.agent.target ?? ""}</span>
          </div>
          <div className="topbar-right">
            <span className={`conn conn-${live.connection}`} data-connection={live.connection}>
              {`${CONNECTION_LABEL[live.connection]} · ${now && live.receivedAt
                ? relativeTime(new Date(live.receivedAt).toISOString(), now) : "—"}`}
            </span>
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
