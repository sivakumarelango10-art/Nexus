"use client";

import { Fragment, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { hasReason, ReasonField } from "@/components/ReasonField";
import { StatusPill } from "@/components/StatusPill";
import { memoryAction } from "@/lib/api";
import type { MemoryEntryRow, MemoryList, MemoryStats } from "@/lib/types";
import { useApi } from "@/lib/use-api";

const KIND_LABEL: Record<string, string> = {
  architecture: "Architecture", bug: "Verified bug", fix: "Successful fix",
  failed_fix: "Failed fix", decision: "Decision", instruction: "Instruction",
  execution: "Execution", policy: "Policy",
};

function EntryRow({ entry, onDone }: { entry: MemoryEntryRow; onDone: (msg: string) => void }) {
  const [mode, setMode] = useState<"none" | "correct" | "forget">("none");
  const [text, setText] = useState(entry.content);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    setBusy(true);
    try {
      if (mode === "correct") {
        const out = await memoryAction<{ corrected_by: number }>(
          { action: "correct", id: entry.id, content: text.trim(), reason: reason.trim() });
        onDone(`Memory #${entry.id} corrected by #${out.corrected_by}.`);
      } else {
        await memoryAction({ action: "forget", id: entry.id, reason: reason.trim() });
        onDone(`Memory #${entry.id} forgotten.`);
      }
      setMode("none");
      setReason("");
    } catch (err) {
      onDone(`Could not ${mode}: ${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className="memory-entry" data-memory-id={entry.id} data-memory-kind={entry.kind}>
      <div className="memory-head">
        <StatusPill value={entry.kind} />
        <strong>{entry.title}</strong>
        {entry.approved ? <span className="muted">approved</span> : null}
        {entry.score !== undefined ? (
          <span className="muted num" title={entry.reasons ? `similarity ${entry.reasons.similarity}`
            + ` (${entry.reasons.method}), recency ${entry.reasons.recency}` : undefined}>
            score {entry.score.toFixed(3)}</span>
        ) : null}
      </div>
      <p className="memory-content">{entry.content}</p>
      <p className="row-sub">
        {(entry.repository ?? "global").split("/").pop()} · {entry.source}
        {entry.source_ref ? ` · ${entry.source_ref}` : ""} · {entry.updated_at.slice(0, 10)}
        {entry.seen_count && entry.seen_count > 1 ? ` · seen ${entry.seen_count}×` : ""}
      </p>
      {mode === "none" ? (
        <div className="memory-actions">
          <button type="button" className="link-btn" onClick={() => setMode("correct")}>
            Correct</button>
          <button type="button" className="link-btn" onClick={() => setMode("forget")}>
            Forget</button>
        </div>
      ) : (
        <div className="triage-form" role="group" aria-label={`${mode} memory ${entry.id}`}>
          {mode === "correct" ? (
            <textarea className="search memory-text" aria-label="Corrected text" maxLength={2000}
              value={text} onChange={(e) => setText(e.target.value)} />
          ) : null}
          <ReasonField label={`Reason to ${mode}`} value={reason} onChange={setReason} />
          <button type="button" className={mode === "forget" ? "btn danger" : "btn"}
            disabled={busy || !hasReason(reason) || (mode === "correct" && !text.trim())}
            onClick={submit}>{mode === "correct" ? "Save correction" : "Forget for good"}</button>
          <button type="button" className="link-btn" onClick={() => setMode("none")}>Cancel</button>
        </div>
      )}
    </li>
  );
}

function AddInstruction({ onDone }: { onDone: (msg: string) => void }) {
  const repos = useApi<{ full_name: string }[]>("/api/repositories");
  const [kind, setKind] = useState<"instruction" | "decision">("instruction");
  const [repository, setRepository] = useState("");
  const [content, setContent] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    setBusy(true);
    try {
      const out = await memoryAction<{ id: number; created: boolean }>({
        action: "add", kind, content: content.trim(), ...(repository ? { repository } : {}) });
      onDone(out.created ? `Memory #${out.id} stored.` : `Memory #${out.id} was already known.`);
      setContent("");
    } catch (err) {
      onDone(`Could not store: ${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="form-grid">
      <label>Kind
        <select aria-label="Memory kind" value={kind}
          onChange={(e) => setKind(e.target.value as "instruction" | "decision")}>
          <option value="instruction">Instruction</option>
          <option value="decision">Technology decision</option>
        </select>
      </label>
      <label>Repository
        <select aria-label="Memory repository" value={repository}
          onChange={(e) => setRepository(e.target.value)}>
          <option value="">All repositories</option>
          {(repos.data ?? []).map((r) => <option key={r.full_name} value={r.full_name}>
            {r.full_name.split("/")[1]}</option>)}
        </select>
      </label>
      {repos.status === "error" ? <p className="field-error span-all" role="alert">
        {`Repositories did not load: ${repos.error}`}</p> : null}
      <textarea className="search memory-text span-all" maxLength={2000}
        placeholder="For example: keep the public API of calc backwards compatible"
        aria-label="Instruction text" value={content}
        onChange={(e) => setContent(e.target.value)} />
      <button type="button" className="btn btn-primary" disabled={busy || content.trim().length < 5}
        onClick={submit}>Remember</button>
      <p className="muted span-all">Agents read instructions first for that repository. They
        inform the agents; they never loosen the autonomy policy.</p>
    </div>
  );
}

export default function Memory() {
  const [rev, setRev] = useState(0);
  const [message, setMessage] = useState("");
  const [query, setQuery] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [kind, setKind] = useState("");
  const stats = useApi<MemoryStats>("/api/memory/stats", rev);
  const params = new URLSearchParams();
  if (submitted) params.set("q", submitted);
  if (kind) params.set("kind", kind);
  params.set("limit", "40");
  const list = useApi<MemoryList>(`/api/memory?${params.toString()}`, rev);

  function done(msg: string) {
    setMessage(msg);
    setRev((r) => r + 1);
  }

  return (
    <div className="grid">
      <p className="action-status span-3" role="status" data-memory-message>{message}</p>
      <Panel id="memory-entries" title="Long-term memory" className="span-2"
        actions={<span className="muted num">{stats.data ? `${stats.data.current} current · `
          + `${stats.data.embedded} embedded` : ""}</span>}>
        <form className="memory-search" role="search"
          onSubmit={(e) => { e.preventDefault(); setSubmitted(query.trim()); }}>
          <input className="search" type="search" maxLength={500} aria-label="Search memory"
            placeholder="Search by meaning, e.g. prisma version" value={query}
            onChange={(e) => { setQuery(e.target.value);
              if (!e.target.value) setSubmitted(""); /* cleared: show everything again */ }} />
          <select aria-label="Filter by kind" value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">All kinds</option>
            {Object.entries(KIND_LABEL).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
          </select>
          <button type="submit" className="btn">Search</button>
        </form>
        <div className="scroll tall" tabIndex={0} role="region" aria-label="Memory entries">
          {list.status === "loading" ? <Skeleton /> : list.status === "error"
            ? <Empty>{`Could not load memory: ${list.error}`}</Empty>
            : list.data.entries.length === 0 ? <Empty>{submitted || kind
              ? "Nothing matches this search." : "Nothing remembered yet."}</Empty> : (
              <ul className="rows memory-list" data-memory-mode={list.data.mode}>
                {list.data.entries.map((e) => <EntryRow key={e.id} entry={e} onDone={done} />)}
              </ul>
            )}
        </div>
      </Panel>
      <Panel id="memory-stats" title="What is remembered">
        {stats.status === "error" ? <Empty>{`Could not load the statistics: ${stats.error}`}</Empty>
          : !stats.data ? <Skeleton /> : (
          <dl className="facts compact" data-memory-stats>
            {Object.entries(KIND_LABEL).map(([k, label]) => (
              <Fragment key={k}><dt>{label}</dt>
                <dd className="num" data-memory-count={k}>{stats.data?.by_kind[k] ?? 0}</dd></Fragment>
            ))}
            <dt>Replaced</dt><dd className="num">{stats.data.superseded}</dd>
            <dt>Embeddings</dt><dd>{stats.data.embedding_models.join(", ") || "—"}</dd>
          </dl>
        )}
      </Panel>
      <Panel id="memory-add" title="Add an instruction" className="span-3">
        <AddInstruction onDone={done} />
      </Panel>
    </div>
  );
}
