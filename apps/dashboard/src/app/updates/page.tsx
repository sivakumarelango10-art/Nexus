"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { hasReason, ReasonField } from "@/components/ReasonField";
import { Stamp } from "@/components/Stamp";
import { StatusPill } from "@/components/StatusPill";
import { getJson, selfCareAction } from "@/lib/api";
import { PROBLEM_STATE, UPDATE_STATUS, duration, headline, inProgress, runningUpdate }
  from "@/lib/self-care";
import type { SelfCare, SelfProblemRow, SelfUpdateRow } from "@/lib/types";

const POLL_MS = 3000;
const short = (sha: string | null | undefined) => (sha ? sha.slice(0, 9) : "unknown");

/** The page's data. The last answer stays on screen while NEXUS restarts during an update. */
function useSelfCare() {
  const [care, setCare] = useState<SelfCare | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [rev, setRev] = useState(0);
  const busy = care !== null && inProgress(care);

  useEffect(() => {
    const controller = new AbortController();
    const load = () => getJson<SelfCare>("/api/self-care", controller.signal)
      .then((data) => { setCare(data); setError(null); })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setError((err as Error).message);
      });
    void load();
    const timer = busy ? setInterval(() => void load(), POLL_MS) : undefined;
    return () => { controller.abort(); clearInterval(timer); };
  }, [busy, rev]);

  return { care, error, reload: useCallback(() => setRev((r) => r + 1), []) };
}

function Steps({ update }: { update: SelfUpdateRow }) {
  return (
    <ol className="task-chain" aria-label={`Steps of update ${update.id}`}>
      {update.steps.map((step) => (
        <li key={step.name}>
          <StatusPill value={step.status} />
          <span>{step.name} <span className="muted num">{duration(step.seconds)}</span></span>
          {step.detail ? <span className="row-sub">{step.detail}</span> : null}
        </li>
      ))}
    </ol>
  );
}

function Install({ sha, disabled, act }: {
  sha: string; disabled: boolean; act: (what: () => Promise<string>) => Promise<void>;
}) {
  const [asking, setAsking] = useState(false);
  if (!asking) {
    return <button type="button" className="btn btn-primary" disabled={disabled}
      onClick={() => setAsking(true)}>Install this version…</button>;
  }
  return (
    <div className="triage-form" role="group" aria-label="Confirm the update">
      <p className="span-all">NEXUS first tests the new version in a separate copy, which takes a
        while. Then it saves the database and restarts, so this page is away for a few minutes. If
        anything fails, NEXUS goes back to the version you have now.</p>
      <button type="button" className="btn btn-primary" disabled={disabled} onClick={() => act(async () => {
        const out = await selfCareAction<{ update_id: number }>(
          { action: "install", sha, confirm: true });
        setAsking(false);
        return `Update #${out.update_id} started.`;
      })}>Test and install {short(sha)}</button>
      <button type="button" className="link-btn" onClick={() => setAsking(false)}>Cancel</button>
    </div>
  );
}

function Problem({ problem: p, blocked, disabled, act }: {
  problem: SelfProblemRow; blocked: string | null; disabled: boolean;
  act: (what: () => Promise<string>) => Promise<void>;
}) {
  const [dismissing, setDismissing] = useState(false);
  const [reason, setReason] = useState("");
  const open = p.state === "open" || p.state === "not_fixed";
  return (
    <li className="memory-entry" data-problem={p.id} data-state={p.state}>
      <div className="memory-head">
        <StatusPill value={p.state} />
        <strong>{p.exception} in {p.function}</strong>
        <span className="muted num">{p.occurrences}×, last</span>
        <Stamp at={p.last_seen_at} />
      </div>
      <p className="row-sub">{PROBLEM_STATE[p.state]}. {p.path}:{p.line}</p>
      {p.message ? <p className="memory-content">{p.message}</p> : null}
      {p.repair?.explanation && p.repair.files.length ? (
        <p className="memory-content">{p.repair.explanation}</p>) : null}
      {p.state === "not_fixed" && p.repair?.problem ? (
        <p className="memory-content">The last try stopped: {p.repair.problem}</p>) : null}
      {p.repair?.diff ? (
        <details className="disclosure"><summary>Show the change ({p.repair.files.join(", ")})</summary>
          <pre className="diff" tabIndex={0} aria-label={`Change for problem ${p.id}`}>
            {p.repair.diff}</pre></details>) : null}
      {p.state === "prepared" ? (
        <p>{p.repair?.pr_url
          ? <a href={p.repair.pr_url} target="_blank" rel="noreferrer">Review the pull request</a>
          : <Link href="/autonomy">Decide in Autonomy &amp; approvals</Link>}</p>) : null}
      {open && p.protected ? (
        <p className="muted">NEXUS may not change this file itself, because it is part of its
          safety code. A person has to fix it.</p>) : null}
      {open && !dismissing ? (
        <div className="memory-actions">
          {p.protected ? null : (
            <button type="button" className="link-btn" disabled={disabled || blocked !== null}
              onClick={() => act(async () => {
                const out = await selfCareAction<{ goal_id: number }>(
                  { action: "repair", id: p.id });
                return `NEXUS is preparing a fix (goal #${out.goal_id}).`;
              })}>Prepare a fix</button>)}
          <button type="button" className="link-btn" onClick={() => setDismissing(true)}>
            Dismiss</button>
        </div>
      ) : null}
      {open && dismissing ? (
        <div className="triage-form" role="group" aria-label={`Dismiss problem ${p.id}`}>
          <ReasonField label="Reason to dismiss" value={reason} onChange={setReason} />
          <button type="button" className="btn" disabled={disabled || !hasReason(reason)}
            onClick={() => act(async () => {
              await selfCareAction({ action: "dismiss", id: p.id, reason: reason.trim() });
              return "Dismissed. It comes back if it happens again.";
            })}>Dismiss until it happens again</button>
          <button type="button" className="link-btn" onClick={() => setDismissing(false)}>
            Cancel</button>
        </div>
      ) : null}
    </li>
  );
}

export default function Updates() {
  const { care, error, reload } = useSelfCare();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  async function act(what: () => Promise<string>) {
    setBusy(true);
    setMessage("");
    try {
      setMessage(await what());
    } catch (err) {
      setMessage((err as Error).message);
    } finally {
      setBusy(false);
      reload();
    }
  }

  const update = care?.update;
  const running = update ? runningUpdate(update.updates) : undefined;
  const check = update?.check ?? null;
  const failed = error && !care
    ? <p className="field-error" role="alert">{`This did not load: ${error}`}</p> : null;

  return (
    <div className="grid">
      <Panel id="version" title="NEXUS version" className="span-2" index={0}
        actions={<button type="button" className="btn btn-sm" disabled={busy || !update?.installed.sha}
          onClick={() => act(async () => {
            await selfCareAction({ action: "check" });
            return "Checked just now.";
          })}>Check for updates</button>}>
        <p className="action-status" role="status">{message}</p>
        {failed ?? (!update ? <Skeleton rows={4} /> : (
          <>
            <p><strong>{headline(update)}</strong>{check ? ` ${check.reason[0]?.toUpperCase()
              ?? ""}${check.reason.slice(1)}.` : ""}</p>
            <dl className="facts compact">
              <dt>Installed</dt>
              <dd>{update.installed.sha
                ? `${update.installed.title} (${short(update.installed.sha)})`
                : update.installed.error}</dd>
              {check?.latest && check.state !== "current" ? (
                <><dt>Newest</dt><dd>{`${check.latest.title} (${short(check.latest.sha)})`}</dd></>
              ) : null}
              <dt>Last check</dt><dd>{check ? <Stamp at={check.checked_at} /> : "never"}</dd>
              <dt>Every night</dt>
              <dd>{{ off: "Nothing: automatic checks are off",
                notify: "Looks for a newer version and tells you",
                install: "Installs a newer version by itself" }[update.mode]}</dd>
            </dl>
            {check?.commits.length ? (
              <details className="disclosure"><summary>What is new ({check.commits.length})</summary>
                <ul>{check.commits.map((c) => <li key={c.sha}>{c.title}</li>)}</ul>
              </details>) : null}
            {check?.state === "ready" && check.latest && !running ? (
              <>
                {update.blockers.length ? (
                  <p className="warn-line">It can&apos;t be installed right now:{" "}
                    {update.blockers.join(" ")}</p>) : null}
                <Install sha={check.latest.sha} act={act}
                  disabled={busy || update.blockers.length > 0} />
              </>) : null}
            {running && error ? (
              <p role="status">NEXUS is restarting. This page looks again by itself.</p>) : null}
          </>
        ))}
      </Panel>

      <Panel id="updates" title="Recent updates" index={1}>
        {failed ?? (!update ? <Skeleton rows={4} /> : update.updates.length === 0
          ? <Empty>No update has been installed from here yet.</Empty> : (
            <ul className="rows memory-list">{update.updates.map((u, i) => (
              <li className="memory-entry" key={u.id} data-update={u.id} data-status={u.status}>
                <div className="memory-head">
                  <StatusPill value={u.status} />
                  <strong>Update #{u.id} to {short(u.to_sha)}</strong>
                  <Stamp at={u.created_at} />
                </div>
                <p className="row-sub">{UPDATE_STATUS[u.status]}</p>
                {u.error ? <p className="memory-content">{u.error}</p> : null}
                {u.status === "installed" && i === 0 ? (
                  <p><button type="button" className="link-btn"
                    onClick={() => window.location.reload()}>Reload to use the new version</button>
                  </p>) : null}
                <details className="disclosure" open={u === running || undefined}>
                  <summary>Steps ({u.steps.length})</summary><Steps update={u} /></details>
              </li>))}
            </ul>))}
      </Panel>

      <Panel id="problems" title="Problems NEXUS found in itself" className="span-3" index={2}>
        {failed ?? (!care ? <Skeleton rows={4} /> : (
          <>
            <p className="muted">When NEXUS&apos;s own code crashes, it is listed here. A fix is
              written and tested in a separate copy, and nothing is sent to GitHub until you
              approve it.</p>
            {care.repair.blocked && care.repair.problems.length ? (
              <p className="warn-line">Fixes can&apos;t be prepared right now:{" "}
                {care.repair.blocked}.</p>) : null}
            {care.repair.problems.length === 0 ? <Empty>No crash has been recorded.</Empty> : (
              <ul className="rows memory-list">{care.repair.problems.map((p) => (
                <Problem key={p.id} problem={p} blocked={care.repair.blocked} disabled={busy}
                  act={act} />))}
              </ul>)}
          </>
        ))}
      </Panel>
    </div>
  );
}
