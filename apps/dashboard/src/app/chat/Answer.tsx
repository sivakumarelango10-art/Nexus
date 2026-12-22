"use client";

import Link from "next/link";
import { useState } from "react";
import { agentAction } from "@/lib/api";
import { answeredBy, WORK_LABEL, type ChatMessageRow, type ChatProposal } from "@/lib/chat";
import { useSecond } from "@/lib/client-stores";
import { parseApiTime } from "@/lib/time";
import { MessageText } from "./MessageText";

/** Work the owner asked for. Nothing runs until they press the button, and the request then takes
 *  the same path as the Agents page: STOP, the autonomy policy and approvals all apply. */
function Proposal({ proposal, stopped, asked }: { proposal: ChatProposal; stopped: boolean;
  asked: string }) {
  const [reason, setReason] = useState(`Asked in chat: ${asked}`.replace(/\s+/g, " ").slice(0, 200));
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const name = proposal.repository.split("/")[1] ?? proposal.repository;
  const label = WORK_LABEL[proposal.kind];
  const blocked = stopped ? "Emergency STOP is on." : proposal.blocked;

  async function start() {
    setBusy(true);
    setResult(null);
    try {
      const out = await agentAction<{ goal_id: number; created: boolean }>({ action: "start",
        kind: proposal.kind, repository: proposal.repository, reason: reason.trim() });
      setResult({ ok: true, text: out.created ? `Started as goal #${out.goal_id}.`
        : `Goal #${out.goal_id} is already doing this.` });
    } catch (err) {
      setResult({ ok: false, text: `Not started: ${(err as Error).message}` });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="chat-proposal" role="group" aria-label={`${label.title} ${name}`}>
      <strong>{`${label.title} ${name}?`}</strong>
      {result?.ok ? <p className="tone-good">{result.text} <Link href="/agents">Follow it on Agents</Link></p>
        : blocked ? <p className="chat-blocked">{`This cannot start now. ${blocked}`}</p> : (
          <>
            <p className="muted">Nothing has started yet.</p>
            <div className="triage-form">
              <input className="search reason" type="text" maxLength={300} value={reason}
                aria-label="Reason (kept in the audit log)"
                onChange={(e) => setReason(e.target.value)} />
              <button type="button" className="btn" onClick={start}
                disabled={busy || reason.trim().length < 5}>{busy ? "Starting…" : label.button}</button>
            </div>
          </>
        )}
      <p className="tone-bad chat-result" role="alert">{result && !result.ok ? result.text : ""}</p>
    </div>
  );
}

function Waiting({ message, local, onStop }: { message: ChatMessageRow; local: boolean;
  onStop: () => void }) {
  const now = useSecond();
  const seconds = now ? Math.max(0, Math.floor((now - parseApiTime(message.created_at)) / 1000)) : 0;
  return (
    <div className="chat-waiting">
      <span className="chat-dots" aria-hidden="true"><i /><i /><i /></span>
      <span>{message.agent ? "Writing an answer" : "Choosing the best agent"}
        {local ? " on this PC. This can take a minute or two." : "."}</span>
      <span className="num muted" aria-hidden="true">{`${seconds} s`}</span>
      <button type="button" className="btn btn-sm" onClick={onStop}>Stop answer</button>
    </div>
  );
}

export function Answer({ message, local, stopped, asked, onStop, onRetry, speaking, onSpeak }: {
  message: ChatMessageRow; local: boolean; stopped: boolean; asked: string; onStop: () => void;
  onRetry: (() => void) | null; speaking: boolean; onSpeak: () => void }) {
  const { route, status } = message;
  const by = answeredBy(message);
  return (
    <article className="chat-answer" data-status={status} data-agent={message.agent ?? undefined}>
      <header>
        <strong>{message.agent_title ?? "NEXUS"}</strong>
        {route.reason ? <span className="muted">{route.reason}</span> : null}
      </header>
      {status === "pending" ? <Waiting message={message} local={local} onStop={onStop} />
        : status === "done" ? <MessageText text={message.content} />
          : <p className={status === "error" ? "chat-failed" : "muted"}>{message.content}</p>}
      {onRetry ? <button type="button" className="btn btn-sm chat-retry" onClick={onRetry}>
        Ask again</button> : null}
      {route.note ? <p className="chat-note">{route.note.text}
        {route.note.href?.startsWith("/") ? <> <Link href={route.note.href}>
          {`Open ${route.note.label}`}</Link></> : null}</p> : null}
      {message.proposal ? <Proposal proposal={message.proposal} stopped={stopped} asked={asked} /> : null}
      {status === "done" ? (
        <footer>
          <button type="button" className="link-btn chat-speak" onClick={onSpeak}>
            {speaking ? "Stop reading" : "Read aloud"}</button>
          {by ? <span>{by}</span> : null}
          {message.sources.length ? <span className="chat-sources">Used:{" "}
            {message.sources.filter((s) => s.href.startsWith("/")).map((s, i) => (
              <Link key={i} href={s.href}>{s.label}</Link>))}</span> : null}
        </footer>
      ) : null}
    </article>
  );
}
