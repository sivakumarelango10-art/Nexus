"use client";

import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { Stamp } from "@/components/Stamp";
import { chatAction, readChat, type ChatConversationRow, type ChatThread } from "@/lib/chat";
import { useLive } from "@/lib/live";
import type { AgentsOverview } from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { appendText, readFlag, readVoice, writeFlag, type VoiceStatus } from "@/lib/voice";
import { Answer } from "./Answer";
import { useRecorder } from "./use-recorder";
import { useSpeaker } from "./use-speaker";

const MAX_TEXT = 4000;
const POLL_MS = 1000;
const IDEAS = ["What needs my attention today?", "Which repository is in the worst shape?",
  "How do I write a good regression test?"];

/** The page's fixed layout; also shown before the URL is known, so nothing moves on load. */
export function ChatFrame({ list, thread, actions }: { list?: ReactNode; thread?: ReactNode;
  actions?: ReactNode }) {
  return (
    <div className="chat" data-page="chat">
      <Panel id="chat-thread" title="Chat with your agents" className="chat-main" actions={actions}>
        {thread ?? <div className="chat-log" />}
      </Panel>
      <Panel id="chat-list" title="Conversations" className="chat-side" index={1}>
        {list ?? <Skeleton rows={4} />}
      </Panel>
    </div>
  );
}

type Loaded = { id: number; thread: ChatThread | null; error: string | null };

/** The open conversation, re-read every second while an answer is being written, and whenever
 *  `revision` changes (a message was sent, or STOP was switched, which decides what may start). */
function useThread(id: number | null, revision: string) {
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  useEffect(() => {
    if (id === null) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      try {
        const thread = await readChat<ChatThread>(id, controller.signal);
        setLoaded({ id, thread, error: null });
        if (thread.messages.at(-1)?.status === "pending") timer = setTimeout(read, POLL_MS);
      } catch (err) {
        if (controller.signal.aborted) return;
        const error = (err as Error).message;
        // keep what is on screen while NEXUS is briefly unreachable, and keep trying
        setLoaded((old) => ({ id, thread: old?.id === id ? old.thread : null, error }));
        timer = setTimeout(read, POLL_MS * 5);
      }
    };
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [id, revision]);
  return loaded?.id === id ? loaded : null;
}

function useConversations(revision: string) {
  const [state, setState] = useState<{ rows: ChatConversationRow[] | null; error: string | null }>(
    { rows: null, error: null });
  useEffect(() => {
    const controller = new AbortController();
    readChat<ChatConversationRow[]>(null, controller.signal)
      .then((rows) => setState({ rows, error: null }))
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setState({ rows: null, error: (err as Error).message });
      });
    return () => controller.abort();
  }, [revision]);
  return state;
}

function useVoiceStatus() {
  const [status, setStatus] = useState<VoiceStatus | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    readVoice(controller.signal).then(setStatus).catch(() => {}); // asked again on first use
    return () => controller.abort();
  }, []);
  return [status, setStatus] as const;
}

const MIC = <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor"
  strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
  <rect x="9" y="4" width="6" height="10" rx="3" /><path d="M6 11.5a6 6 0 0 0 12 0M12 17.5V20" /></svg>;

/** Shown once, before the browser asks for the microphone. */
function MicrophoneNotice({ onAccept, onDecline }: { onAccept: () => void; onDecline: () => void }) {
  return (
    <div className="chat-notice" role="group" aria-label="Before you use the microphone">
      <p>Your recording is sent to Sarvam, a cloud service, to be turned into text. General answers
        you have read aloud are sent there too. NEXUS keeps no recording, but Sarvam&apos;s own terms
        apply: check in your Sarvam account whether your data may be used for training.</p>
      <p>In a private conversation the microphone is off. Elsewhere, do not mention a private
        repository by voice: Sarvam hears the recording before NEXUS can check it.</p>
      <span className="chat-waiting">
        <button type="button" className="btn btn-sm" autoFocus onClick={onAccept}>Use the microphone</button>
        <button type="button" className="link-btn" onClick={onDecline}>Not now</button>
      </span>
    </div>
  );
}

function openConversation(id: number | null) {
  window.history.pushState(null, "", id === null ? "/chat" : `/chat?c=${id}`);
}

function ConversationList({ rows, error, open, onDelete }: { rows: ChatConversationRow[] | null;
  error: string | null; open: number | null; onDelete: (id: number) => void }) {
  const [confirm, setConfirm] = useState<number | null>(null);
  if (error) return <Empty>{`Could not load conversations: ${error}`}</Empty>;
  if (!rows) return <Skeleton rows={4} />;
  if (rows.length === 0) return <Empty>No conversations yet. Your first message starts one.</Empty>;
  return (
    <ul className="chat-convs" aria-label="Conversations">
      {rows.map((c) => (
        <li key={c.id} data-conversation={c.id}>
          <button type="button" className="chat-conv" aria-current={c.id === open || undefined}
            onClick={() => openConversation(c.id)}>
            <span className="chat-conv-title">{c.title}</span>
            <span className="row-sub"><Stamp at={c.updated_at} className="ts" />
              {c.private ? " · stays on this PC" : ""}</span>
          </button>
          {confirm === c.id ? (
            <span className="chat-confirm">
              <button type="button" className="btn btn-sm danger"
                onClick={() => { setConfirm(null); onDelete(c.id); }}>Delete for good</button>
              <button type="button" className="link-btn" onClick={() => setConfirm(null)}>Keep</button>
            </span>
          ) : <button type="button" className="link-btn chat-delete" aria-label={`Delete ${c.title}`}
            onClick={() => setConfirm(c.id)}>Delete</button>}
        </li>
      ))}
    </ul>
  );
}

export function ChatView() {
  const param = Number(useSearchParams().get("c"));
  const open = Number.isSafeInteger(param) && param > 0 ? param : null;
  const live = useLive();
  const stopped = live.state?.stop ?? false;
  const [revision, setRevision] = useState(0);
  const [text, setText] = useState("");
  const [agent, setAgent] = useState("");
  const [repository, setRepository] = useState("");
  const [keepLocal, setKeepLocal] = useState(false);
  const [web, setWeb] = useState(false);
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const loaded = useThread(open, `${revision}:${stopped}`);
  const thread = loaded?.thread ?? null;
  const last = thread?.messages.at(-1);
  const waiting = last?.status === "pending";
  const [voice, setVoice] = useVoiceStatus();
  const [dictated, setDictated] = useState(false);
  const [asking, setAsking] = useState(false);
  const [readAnswers, setReadAnswers] = useState(() => readFlag("read-answers"));
  const repos = useApi<{ full_name: string; is_private?: boolean }[]>("/api/repositories");
  // the chosen repository counts too: a question about a private one makes the conversation private
  const isPrivate = keepLocal || Boolean(thread?.private)
    || Boolean(repos.data?.find((r) => r.full_name === repository)?.is_private);
  const speaker = useSpeaker(setProblem);
  const recorder = useRecorder({ maxSeconds: voice?.max_seconds ?? 30, onProblem: setProblem,
    target: isPrivate ? null : { conversation: open, repository },
    onText: (words) => {
      setText((old) => appendText(old, words).slice(0, MAX_TEXT));
      setDictated(true);
      input.current?.focus();
    } });
  const recording = recorder.phase !== "idle";
  const list = useConversations(`${revision}:${last?.id ?? 0}:${last?.status ?? ""}`);
  const agents = useApi<AgentsOverview>("/api/agents");
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {  // a new message or a finished answer: read from the last question down
    const box = log.current;
    const asked = box?.querySelectorAll<HTMLElement>(".chat-question");
    const latest = asked?.[asked.length - 1];
    if (box && latest) box.scrollTop = latest.offsetTop - box.offsetTop - 4;
  }, [open, last?.id, last?.status]);

  const expected = useRef<number | null>(null);
  const { speak, stop: silence } = speaker;
  useEffect(() => {  // read an answer aloud only when it was written while the page was open
    if (last?.status === "pending") expected.current = last.id;
    else if (last && expected.current === last.id) {
      expected.current = null;
      if (readAnswers && last.status === "done") void speak(last.id);
    }
  }, [last, readAnswers, speak]);
  useEffect(() => silence, [open, silence]);

  async function dictate() {
    speaker.stop();
    setProblem(null);
    let status = voice;
    if (!status?.available) { // the key may have been stored since the page was opened
      try {
        status = await readVoice();
        setVoice(status);
      } catch (err) {
        setProblem((err as Error).message);
        return;
      }
    }
    if (!status.available) {
      setProblem(`Voice needs your Sarvam key. In PowerShell, in the NEXUS folder, run: ${status.setup}`);
    } else if (!readFlag("consent")) setAsking(true);
    else void recorder.start();
  }

  async function ask(message: string) {
    if (!message.trim() || sending || waiting || recording) return;
    setSending(true);
    setProblem(null);
    try {
      const out = await chatAction<{ conversation_id: number }>({ action: "ask", text: message,
        ...(open ? { conversation_id: open } : {}), ...(agent ? { agent } : {}),
        ...(repository ? { repository } : {}), ...(keepLocal ? { keep_local: true } : {}),
        ...(dictated ? { spoken: true } : {}), ...(web && !isPrivate ? { web: true } : {}) });
      setText("");
      setDictated(false);
      if (out.conversation_id !== open) openConversation(out.conversation_id);
      setRevision((r) => r + 1);
    } catch (err) {
      setProblem(`Not sent: ${(err as Error).message}`);
    } finally {
      setSending(false);
      input.current?.focus();
    }
  }

  async function act(action: "cancel" | "delete", id: number) {
    setProblem(null);
    try {
      await chatAction({ action, id });
      if (action === "delete" && id === open) openConversation(null);
    } catch (err) {
      setProblem((err as Error).message);
    }
    setRevision((r) => r + 1);
  }

  function onKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    // Enter sends, Shift+Enter is a new line; an input method composing a word keeps its Enter
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    void ask(text);
  }

  const messages = thread?.messages ?? [];
  const question = (id: number | null) => messages.find((m) => m.id === id)?.content ?? "";
  const hint = recorder.phase === "recording"
    ? `Listening, ${recorder.seconds} of ${voice?.max_seconds ?? 30} seconds. Your words appear in the box to check before you send.`
    : recorder.phase === "writing" ? "Turning your recording into text."
    : recorder.phase === "starting" ? "Starting the microphone."
    : isPrivate
    ? "This conversation stays on this PC, so answers are slower and the microphone is off."
    : web ? (stopped ? "Emergency STOP is on, so the web is not used until you resume."
      : "NEXUS looks things up for you. Search words go to the search service, never the name of a private repository.")
    : "General questions use a cloud model. Private repositories and pasted code stay on this PC.";

  return (
    <ChatFrame
      actions={<button type="button" className="btn btn-sm" disabled={open === null}
        onClick={() => { openConversation(null); setProblem(null); input.current?.focus(); }}>
        New conversation</button>}
      list={<ConversationList rows={list.rows} error={list.error} open={open}
        onDelete={(id) => void act("delete", id)} />}
      thread={<>
        <div className="chat-log" ref={log} role="log" aria-label="Messages" tabIndex={0}>
          {open === null ? (
            <div className="chat-start">
              <p>Ask anything. NEXUS picks the agent that fits your question and tells you why, or
                you can choose one yourself.</p>
              <p className="muted">{stopped
                ? "Emergency STOP is on: agents can answer, but no work can start."
                : "Agents only answer here. Work starts when you press its button."}</p>
              <ul>{IDEAS.map((idea) => <li key={idea}><button type="button" className="btn"
                onClick={() => { setText(idea); input.current?.focus(); }}>{idea}</button></li>)}</ul>
            </div>
          ) : !thread ? (loaded?.error
            ? <Empty>{`Could not open this conversation: ${loaded.error}`}</Empty> : <Skeleton rows={4} />)
            : messages.map((m) => m.role === "user"
              ? <p key={m.id} className="chat-question">{m.content}</p>
              : <Answer key={m.id} message={m} local={thread.private} stopped={stopped}
                asked={question(m.reply_to)} onStop={() => void act("cancel", m.id)}
                onRetry={m === last && (m.status === "error" || m.status === "cancelled")
                  ? () => void ask(question(m.reply_to)) : null}
                speaking={speaker.speaking === m.id}
                onSpeak={() => speaker.speaking === m.id ? speaker.stop() : void speaker.speak(m.id)} />)}
        </div>
        <form className="chat-composer" onSubmit={(e) => { e.preventDefault(); void ask(text); }}>
          <p className="chat-problem" role="alert">{problem
            ?? (thread && loaded?.error ? `Connection lost, retrying: ${loaded.error}` : "")}</p>
          {asking ? <MicrophoneNotice onDecline={() => { setAsking(false); input.current?.focus(); }}
            onAccept={() => { writeFlag("consent", true); setAsking(false); void recorder.start(); }} /> : null}
          <div className="chat-input">
            <textarea ref={input} className="search" rows={2} maxLength={MAX_TEXT} value={text}
              aria-label="Message" placeholder="Ask your agents" onKeyDown={onKey}
              onChange={(e) => { setText(e.target.value); if (!e.target.value) setDictated(false); }} />
            {recording ? <button type="button" className="btn chat-mic" data-live={recorder.phase === "recording"}
              disabled={recorder.phase !== "recording"} onClick={recorder.stop}>Done</button>
              : <button type="button" className="btn chat-mic" aria-label="Speak your message"
                title="Speak your message" disabled={isPrivate || sending || asking}
                onClick={() => void dictate()}>{MIC}</button>}
            {recording ? <button type="button" className="btn chat-send chat-cancel"
              onClick={recorder.cancel}>Cancel</button> : <button type="submit" className="btn chat-send"
              disabled={!text.trim() || sending || waiting}>{sending ? "Sending…" : "Send"}</button>}
          </div>
          <div className="chat-options">
            <label>Agent
              <select aria-label="Agent" value={agent} onChange={(e) => setAgent(e.target.value)}>
                <option value="">Best fit (automatic)</option>
                {(agents.data?.roles ?? []).map((r) => <option key={r.role} value={r.role}>
                  {r.title}</option>)}
              </select></label>
            <label>Repository
              <select aria-label="Repository" value={repository} onChange={(e) => setRepository(e.target.value)}>
                <option value="">Any I mention</option>
                {(repos.data ?? []).map((r) => <option key={r.full_name} value={r.full_name}>
                  {r.full_name.split("/")[1]}</option>)}
              </select></label>
            <label className="check"><input type="checkbox" checked={keepLocal || Boolean(thread?.private)}
              disabled={Boolean(thread?.private)} onChange={(e) => setKeepLocal(e.target.checked)} />
              Keep on this PC</label>
            <label className="check"><input type="checkbox" checked={web && !isPrivate}
              disabled={isPrivate} onChange={(e) => setWeb(e.target.checked)} />
              Search the web</label>
            <label className="check"><input type="checkbox" checked={readAnswers} onChange={(e) => {
              setReadAnswers(e.target.checked);
              writeFlag("read-answers", e.target.checked);
              if (!e.target.checked) speaker.stop();
            }} />Read answers aloud</label>
          </div>
          <p className="chat-privacy muted">{hint}</p>
          <p className="visually-hidden" role="status">{recorder.phase === "recording" ? "Listening"
            : recorder.phase === "writing" ? "Turning your recording into text" : ""}</p>
        </form>
      </>}
    />
  );
}
