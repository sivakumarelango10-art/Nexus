"use client";

import { useDeferredValue, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { hasReason, ReasonField } from "@/components/ReasonField";
import { StatusPill } from "@/components/StatusPill";
import { autonomyAction, istStamp } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import { revealPanel } from "@/lib/reveal";
import type {
  ApprovalRow, AutonomyEvent, AutonomyOverview, EffectivePolicy,
} from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { useEdits } from "@/lib/use-edits";
import { useQueryRepo } from "@/lib/use-query-param";

const MODE_LABEL: Record<number, string> = { 1: "1 · Observe", 2: "2 · Analyze", 3: "3 · Assist",
  4: "4 · Controlled", 5: "5 · Full workflow" };
const OP_LABEL: Record<string, string> = { scan: "Scan", ai_analysis: "AI analysis",
  propose_patch: "Prepare patches", branch_push: "Push feature branches",
  open_pr: "Open pull requests", merge: "Merge", create_repo: "Create repositories" };
const OP_SHORT: Record<string, string> = { scan: "Scan", ai_analysis: "AI", propose_patch: "Patch",
  branch_push: "Branch", open_pr: "PR", merge: "Merge", create_repo: "New repo" };
const KIND_LABEL: Record<string, string> = { branch_push: "feature branch", open_pr: "pull request", merge: "merge",
  create_repo: "new repository" };
/** What approving starts, so nobody has to guess from the title. */
const KIND_EFFECT: Record<string, string> = {
  branch_push: "Approving pushes this exact change to its own nexus/ branch. Nothing is merged.",
  open_pr: "Approving opens this pull request. Nothing is merged.",
  merge: "Approving merges this exact commit if its checks still pass.",
  create_repo: "Approving creates this private repository with its starter files.",
};

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : "request failed";
}

/** Shown while a form differs from what NEXUS has stored. */
function Unsaved({ show, onDiscard }: { show: boolean; onDiscard: () => void }) {
  return show ? (
    <p className="unsaved">Unsaved changes.{" "}
      <button type="button" className="link-btn" onClick={onDiscard}>Discard them</button></p>
  ) : null;
}

/* ------------------------------------------------------------------ global */
function GlobalForm({ data, onDone }: { data: AutonomyOverview; onDone: (msg: string) => void }) {
  const g = data.global;
  const { edits, edit, discard, saved } = useEdits<{ mode: number; defaultMode: number;
    ops: Record<string, string> }>(g);
  const mode = edits.mode ?? g.mode;
  const defaultMode = edits.defaultMode ?? g.default_mode;
  const ops: Record<string, string> = { ...g.operations, ...edits.ops };
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const changed = mode !== g.mode || defaultMode !== g.default_mode
    || Object.entries(ops).some(([op, p]) => p !== (g.operations[op] ?? "inherit"));

  async function save() {
    setBusy(true);
    try {
      const clean = Object.fromEntries(Object.entries(ops).filter(([, p]) => p !== "inherit"));
      await autonomyAction({ action: "global", mode, default_mode: defaultMode, operations: clean,
        reason: reason.trim() });
      setReason("");
      saved();
      onDone(`Saved: global limit ${MODE_LABEL[mode]}, repositories default to ${MODE_LABEL[defaultMode]}.`);
    } catch (err) {
      onDone(`Not saved: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="detail autonomy-form">
      <p className="muted">The global limit caps every repository; repositories without their own
        policy use the default. Overrides can only make an operation stricter.</p>
      <div className="form-grid">
        <label>Global limit
          <select aria-label="Global limit" value={mode} onChange={(e) => edit({ mode: Number(e.target.value) })}>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        <label>Default for repositories
          <select aria-label="Default for repositories" value={defaultMode} onChange={(e) => edit({ defaultMode: Number(e.target.value) })}>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        {data.operations.filter((op) => op !== "scan").map((op) => (
          <label key={op}>{OP_LABEL[op] ?? op}
            <select aria-label={`Global: ${OP_LABEL[op] ?? op}`} value={ops[op] ?? "inherit"}
              onChange={(e) => edit({ ops: { ...edits.ops, [op]: e.target.value } })}>
              <option value="inherit">As the mode allows</option>
              <option value="approval">Always ask me</option>
              <option value="deny">Never</option>
            </select>
          </label>
        ))}
      </div>
      <div className="triage-form">
        <ReasonField value={reason} onChange={setReason} />
        <button type="button" className="btn btn-sm btn-primary" onClick={save}
          disabled={busy || !changed || !hasReason(reason)}>Save</button>
      </div>
      <Unsaved show={changed} onDiscard={discard} />
      <p className="muted note">New repositories always need your approval; a real repository is
        never merged without it; feature-branch pushes require{" "}
        <code>NEXUS_BRANCH_PUSH_ENABLED</code> and scope policy, and broader writes require{" "}
        <code>NEXUS_WRITE_ALLOWLIST</code>.</p>
    </div>
  );
}

/* ------------------------------------------------------------------ kill switch */
function KillSwitch({ data, onDone }: { data: AutonomyOverview; onDone: (msg: string) => void }) {
  const [armed, setArmed] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const g = data.global;

  async function engage() {
    setBusy(true);
    try {
      const r = await autonomyAction<{ cancelled: number; cancel_requested: number[] }>(
        { action: "kill", reason: reason.trim() });
      onDone(`Kill switch engaged: ${r.cancelled} queued job(s) cancelled, `
        + `${r.cancel_requested.length} running job(s) asked to stop.`);
      setArmed(false);
      setReason("");
    } catch (err) {
      onDone(`Kill switch failed: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="detail" data-kill-state={g.stop ? "engaged" : "ready"}>
      <dl className="facts compact">
        <dt>Emergency stop</dt><dd><StatusPill value={g.stop ? "stopped" : "armed"} /></dd>
        <dt>Global limit</dt><dd>{MODE_LABEL[g.mode]}</dd>
        {g.mode_before_kill ? <><dt>Before kill switch</dt><dd>{MODE_LABEL[g.mode_before_kill]}</dd></> : null}
      </dl>
      <p className="muted">Stops every side effect, cancels queued jobs, asks running jobs to stop
        at their next safe point and drops the global limit to Observe. Resuming clears only the
        stop: raise the limit again yourself.</p>
      {!armed ? (
        <button type="button" className="btn btn-stop" onClick={() => setArmed(true)}>
          Engage kill switch…</button>
      ) : (
        <div className="triage-form" role="group" aria-label="Confirm kill switch">
          <ReasonField value={reason} onChange={setReason} />
          <button type="button" className="btn btn-sm btn-stop" onClick={engage}
            disabled={busy || !hasReason(reason)}>Confirm</button>
          <button type="button" className="btn btn-sm" disabled={busy}
            onClick={() => setArmed(false)}>Cancel</button>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ approvals */
function ApprovalCard({ row, stopped, onDone }: {
  row: ApprovalRow; stopped: boolean; onDone: (msg: string) => void;
}) {
  const now = useNow();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const canRenew = row.status === "expired" && row.kind === "create_repo" && row.subject_id !== null;
  const why = Array.isArray(row.details.why) ? (row.details.why as string[]) : [];

  async function decide(decision: "approve" | "reject") {
    setBusy(true);
    try {
      const r = await autonomyAction<{ worker_started: boolean }>(
        { action: "decide", id: row.id, decision, reason: hasReason(reason) ? reason.trim()
          : `${decision === "approve" ? "Approved" : "Rejected"} on the dashboard without a note` });
      onDone(decision === "approve"
        ? `Approved #${row.id}. ${r.worker_started ? "A worker started to carry it out."
          : "It runs with the next worker or daily cycle."}`
        : `Rejected #${row.id}. NEXUS will not ask about this change again for 30 days.`);
    } catch (err) {
      onDone(`Not saved: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function renew() {
    setBusy(true);
    try {
      const r = await autonomyAction<{ approval: ApprovalRow }>(
        { action: "renew", id: row.id, reason: "Asked again on the dashboard" });
      onDone(`Asked again as #${r.approval.id}. It is under "Waiting for you".`);
    } catch (err) {
      onDone(`Could not ask again: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className="card approval" data-approval-status={row.status} data-approval-kind={row.kind}>
      <div className="card-head">
        <strong className="approval-title">{row.title}</strong>
        <span className="ts">{now ? istStamp(row.created_at, now) : ""}</span>
      </div>
      <div className="card-meta">
        <StatusPill value={row.status} />
        <span className="tag">{KIND_LABEL[row.kind] ?? row.kind}</span>
        {row.risk_tier ? <span className="tag">risk {row.risk_tier}</span> : null}
        <span className="row-sub">{row.repository}</span>
      </div>
      {why.length ? <ul className="gate">{why.slice(-3).map((w) => <li key={w}>{w}</li>)}</ul> : null}
      {row.kind === "create_repo" ? (
        <p className="muted">{String(row.details.title ?? "")} · template {String(row.details.template ?? "")}
          {" "}· private</p>
      ) : null}
      {row.diff ? (
        <details>
          <summary>Diff (pinned: this exact change)</summary>
          <pre className="diff">{row.diff}</pre>
        </details>
      ) : null}
      {row.status === "pending" ? (
        <div className="triage-form" role="group" aria-label={`Decide approval ${row.id}`}>
          <input className="search" type="text" maxLength={500} value={reason}
            placeholder="Note for the audit log (optional)"
            aria-label="Note for the audit log (optional)"
            onChange={(e) => setReason(e.target.value)} />
          <button type="button" className="btn btn-sm btn-resume" onClick={() => decide("approve")}
            disabled={busy || stopped}>Approve</button>
          <button type="button" className="btn btn-sm btn-stop" onClick={() => decide("reject")}
            disabled={busy}>Reject</button>
          <p className="muted note">{stopped
            ? "Approve is off while the emergency stop is on, because nothing could run. You can still reject."
            : KIND_EFFECT[row.kind]}{now ? ` Answer by ${istStamp(row.expires_at, now)}.` : ""}</p>
        </div>
      ) : canRenew ? (
        <div className="triage-form">
          <p className="muted note">Nobody answered in time, so NEXUS did nothing.</p>
          <button type="button" className="btn btn-sm" onClick={renew} disabled={busy}>Ask me again</button>
        </div>
      ) : row.reason ? <p className="muted">{`${row.decided_by ?? ""}: ${row.reason}`}</p> : null}
      {row.error ? <p className="muted">{`Error: ${row.error}`}</p> : null}
    </li>
  );
}

/* ------------------------------------------------------------------ repository policy */
type LimitKey = "max_files" | "max_lines" | "max_prs_per_day";
/** The upper ends are the API's hard limits; it checks them again. */
const LIMITS: { key: LimitKey; label: string; max: number }[] = [
  { key: "max_files", label: "Files per fix", max: 10 },
  { key: "max_lines", label: "Lines per fix", max: 300 },
  { key: "max_prs_per_day", label: "Pull requests a day", max: 10 }];

function PolicyEditor({ policy, data, onDone }: {
  policy: EffectivePolicy; data: AutonomyOverview; onDone: (msg: string) => void;
}) {
  const stored = policy.policy;
  const { edits, edit, discard, saved } = useEdits<{ mode: string; ops: Record<string, string>;
    cats: string[]; maxRisk: string; rollback: string; limits: Record<string, string>;
    note: string }>(policy);
  const mode = edits.mode ?? (stored?.mode ? String(stored.mode) : "");
  const ops: Record<string, string> = { ...stored?.operations, ...edits.ops };
  const cats = edits.cats ?? stored?.repair_categories ?? policy.repair_categories;
  const maxRisk = edits.maxRisk ?? stored?.max_risk ?? "";
  const rollback = edits.rollback ?? stored?.rollback ?? "";
  const note = edits.note ?? stored?.note ?? "";
  const limit = (key: LimitKey) => edits.limits?.[key] ?? String(stored?.[key] ?? "");
  const limitsOk = LIMITS.every(({ key, max }) => limit(key) === ""
    || (/^\d+$/.test(limit(key)) && Number(limit(key)) <= max));
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function save() {
    setBusy(true);
    try {
      const operations = Object.fromEntries(Object.entries(ops).filter(([, p]) => p !== "inherit"));
      await autonomyAction({ action: "repo", repo: policy.full_name, reason: reason.trim(), fields: {
        mode: mode ? Number(mode) : null, operations, repair_categories: cats,
        max_risk: maxRisk || null, rollback: rollback || null, note: note.trim() || null,
        ...Object.fromEntries(LIMITS.map(({ key }) =>
          [key, limit(key) === "" ? null : Number(limit(key))])) } });
      setReason("");
      saved();
      onDone(`Saved the policy for ${policy.full_name}.`);
    } catch (err) {
      onDone(`Not saved: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function reset() {
    setBusy(true);
    try {
      await autonomyAction({ action: "reset", repo: policy.full_name, reason: reason.trim() });
      setReason("");
      saved();
      onDone(`${policy.full_name} now follows the defaults.`);
    } catch (err) {
      onDone(`Not reset: ${errorText(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="detail autonomy-form" data-policy-repo={policy.full_name}>
      <p>
        <strong>{MODE_LABEL[policy.mode]}</strong>{" "}
        <span className="muted">{policy.source === "repository" ? "(own policy)"
          : policy.source === "fixture" ? "(private test fixture)" : "(default)"}
          {policy.mode < (policy.policy?.mode ?? 0) ? " · capped by the global limit" : ""}</span>
      </p>
      <ul className="op-list">
        {Object.entries(policy.operations).map(([op, d]) => (
          <li key={op} title={d.reasons.join("\n")}>
            <span>{OP_LABEL[op] ?? op}</span><StatusPill value={d.permission} />
          </li>
        ))}
      </ul>
      <div className="form-grid">
        <label>Mode
          <select aria-label="Mode" value={mode} onChange={(e) => edit({ mode: e.target.value })}>
            <option value="">Default</option>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        {["open_pr", "merge", "branch_push", "propose_patch"].map((op) => (
          <label key={op}>{OP_LABEL[op]}
            <select aria-label={OP_LABEL[op]} value={ops[op] ?? "inherit"} onChange={(e) => edit({ ops: { ...edits.ops, [op]: e.target.value } })}>
              <option value="inherit">As the mode allows</option>
              <option value="approval">Always ask me</option>
              <option value="deny">Never</option>
            </select>
          </label>
        ))}
        <label>Automatic risk limit
          <select aria-label="Automatic risk limit" value={maxRisk} onChange={(e) => edit({ maxRisk: e.target.value })}>
            <option value="">Default ({data.defaults.max_risk})</option>
            <option value="low">Low</option>
            <option value="medium">Medium</option>
          </select>
        </label>
        <label>On failure
          <select aria-label="On failure" value={rollback} onChange={(e) => edit({ rollback: e.target.value })}>
            <option value="">Default (delete branch)</option>
            <option value="delete_branch">Delete the NEXUS branch</option>
            <option value="keep_branch">Keep the branch for inspection</option>
          </select>
        </label>
        {LIMITS.map(({ key, label, max }) => (
          <label key={key}>{label}
            <input className="search" type="number" inputMode="numeric" min={0} max={max} step={1}
              placeholder={`Default (${data.defaults[key]})`} value={limit(key)}
              onChange={(e) => edit({ limits: { ...edits.limits, [key]: e.target.value } })} />
          </label>
        ))}
        <label className="span-all">Note to yourself
          <input className="search" type="text" maxLength={300} value={note}
            onChange={(e) => edit({ note: e.target.value })} />
        </label>
      </div>
      <fieldset className="cat-set">
        <legend>Repaired without asking (mode 4–5)</legend>
        {data.categories.map((c) => (
          <label key={c} className="check">
            <input type="checkbox" checked={cats.includes(c)}
              onChange={(e) => edit({ cats: e.target.checked ? [...cats, c]
                : cats.filter((x) => x !== c) })} />
            {c}
          </label>
        ))}
      </fieldset>
      <p className="muted">{`Limits: ${policy.max_files} files, ${policy.max_lines} lines, `
        + `${policy.max_prs_per_day} PR a day. Writes ${policy.write_authorized
          ? "authorised" : "not authorised (not in NEXUS_WRITE_ALLOWLIST)"}.`}</p>
      <div className="triage-form">
        <ReasonField value={reason} onChange={setReason} />
        <button type="button" className="btn btn-sm btn-primary" onClick={save}
          disabled={busy || !limitsOk || !hasReason(reason)}>Save</button>
        <button type="button" className="btn btn-sm" onClick={reset}
          disabled={busy || !stored || !hasReason(reason)}>Reset to defaults</button>
      </div>
      {limitsOk ? null : <p className="field-error" role="alert">{`Limits are whole numbers: ${
        LIMITS.map((l) => `${l.label.toLowerCase()} 0 to ${l.max}`).join(", ")}.`}</p>}
      <Unsaved show={Object.keys(edits).length > 0} onDiscard={discard} />
    </div>
  );
}

/* ------------------------------------------------------------------ page */
export default function Autonomy() {
  const { state } = useLive();
  const now = useNow();
  const [rev, setRev] = useState(0);
  const [message, setMessage] = useState("");
  const [filter, setFilter] = useState<"pending" | "all">("pending");
  const [query, setQuery] = useState("");
  const deferred = useDeferredValue(query.trim().toLowerCase());
  const [selected, setSelected] = useQueryRepo("repo");
  const pendingCount = state?.autonomy?.pending_approvals;
  const overview = useApi<AutonomyOverview>("/api/autonomy", `${rev}:${state?.stop}`);
  const approvals = useApi<ApprovalRow[]>(
    `/api/approvals?limit=50${filter === "pending" ? "&status=pending" : ""}`, `${rev}:${pendingCount}`);
  const history = useApi<AutonomyEvent[]>("/api/autonomy/history?limit=40", rev);

  function done(msg: string) {
    setMessage(msg);
    setRev((r) => r + 1);
  }

  const repos = overview.data?.repositories.filter((r) => !deferred
    || r.full_name.toLowerCase().includes(deferred)) ?? [];
  const current = overview.data?.repositories.find((r) => r.full_name === selected) ?? null;

  return (
    <div className="grid">
      <p className="action-status span-3" role="status" data-autonomy-message>{message}</p>
      <Panel id="autonomy-global" title="Global autonomy" className="span-2">
        <div className="scroll mid">
          {overview.status === "loading" ? <Skeleton rows={6} /> :
            overview.status === "error" ? <Empty>{`Could not load autonomy settings: ${overview.error}`}</Empty> :
            <GlobalForm data={overview.data} onDone={done} />}
        </div>
      </Panel>
      <Panel id="autonomy-kill" title="Kill switch">
        <div className="scroll mid">
          {overview.status === "loading" ? <Skeleton rows={4} /> :
            overview.status === "error" ? <Empty>Kill switch unavailable: the API is not reachable.</Empty> :
            <KillSwitch data={overview.data} onDone={done} />}
        </div>
      </Panel>
      <Panel id="approvals" title="Approvals" className="span-3" actions={
        <div className="seg" role="group" aria-label="Show approvals">
          {(["pending", "all"] as const).map((f) => (
            <button key={f} type="button" aria-pressed={filter === f} onClick={() => setFilter(f)}>
              {f === "pending" ? "Waiting for you" : "All"}</button>
          ))}
        </div>}>
        <div className="scroll tall">
          {approvals.status === "loading" ? <Skeleton rows={6} /> :
            approvals.status === "error" ? <Empty>{`Could not load approvals: ${approvals.error}`}</Empty> :
            approvals.data.length === 0 ? <Empty>{filter === "pending"
              ? "Nothing is waiting for your approval." : "No approvals yet."}</Empty> : (
              <ul className="cards approval-cards">
                {approvals.data.map((a) => <ApprovalCard key={`${a.id}:${a.status}`} row={a}
                  stopped={state?.stop ?? false} onDone={done} />)}
              </ul>
            )}
        </div>
      </Panel>
      <Panel id="repo-policies" title="Repository policies" className="span-2" actions={
        <input className="search" type="search" placeholder="Filter repositories"
          aria-label="Filter repository policies" value={query}
          onChange={(e) => setQuery(e.target.value)} />}>
        <div className="scroll tall">
          {overview.status === "loading" ? <Skeleton rows={10} /> :
            overview.status === "error" ? <Empty>{`Could not load policies: ${overview.error}`}</Empty> :
            repos.length === 0 ? <Empty>No repositories match.</Empty> : (
              <table className="table stack policy-table">
                <thead>
                  <tr><th>Repository</th><th>Mode</th><th>Pull requests</th><th>Merge</th>
                    <th>Writes</th></tr>
                </thead>
                <tbody>
                  {repos.map((r) => (
                    <tr key={r.full_name} className={selected === r.full_name ? "selected" : undefined}>
                      <td><button type="button" className="link-btn"
                        aria-pressed={selected === r.full_name}
                        onClick={() => { setSelected(r.full_name); revealPanel("policy-editor"); }}>{r.full_name.split("/")[1]}</button>
                        {r.source !== "default" ? <span className="tag">{r.source === "fixture" ? "fixture" : "policy"}</span> : null}
                      </td>
                      <td data-label="Mode">{MODE_LABEL[r.mode]}</td>
                      <td data-label="Pull requests"><StatusPill value={r.operations.open_pr?.permission} /></td>
                      <td data-label="Merge"><StatusPill value={r.operations.merge?.permission} /></td>
                      <td data-label="Writes">{r.write_authorized ? "authorised" : "read-only"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
      </Panel>
      <Panel id="policy-editor" title={current ? `Policy · ${current.full_name.split("/")[1]}` : "Policy"}>
        <div className="scroll tall">
          {!current || overview.status !== "ok" ? <Empty>Select a repository to see and change what NEXUS may do there.</Empty> :
            <PolicyEditor key={current.full_name} policy={current} data={overview.data} onDone={done} />}
        </div>
      </Panel>
      <Panel id="mode-matrix" title="What each mode allows" className="span-3">
        <div className="scroll" tabIndex={0} role="region" aria-label="What each mode allows">
          {overview.status === "error" ? <Empty>{`Could not load the modes: ${overview.error}`}</Empty> :
            overview.status !== "ok" ? <Skeleton rows={5} /> : (
            <table className="table matrix">
              <thead>
                <tr><th>Mode</th>{overview.data.operations.map((op) => <th key={op} title={OP_LABEL[op]}>{OP_SHORT[op] ?? op}</th>)}</tr>
              </thead>
              <tbody>
                {overview.data.modes.map((m) => (
                  <tr key={m.mode} aria-current={m.mode === overview.data.global.mode ? "true" : undefined}>
                    <td className="mode-cell"><strong>{MODE_LABEL[m.mode]}</strong>
                      {m.mode === overview.data.global.mode ? <span className="tag">global limit</span> : null}
                      <span className="mode-summary">{m.summary}</span></td>
                    {overview.data.operations.map((op) => <td key={op}><StatusPill value={m.operations[op]} /></td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </Panel>
      <Panel id="autonomy-history" title="Autonomy history" className="span-3">
        <div className="scroll" tabIndex={0} role="region" aria-label="Autonomy history">
          {history.status === "loading" ? <Skeleton /> :
            history.status === "error" ? <Empty>{`Could not load history: ${history.error}`}</Empty> :
            history.data.length === 0 ? <Empty>No autonomy changes or decisions yet.</Empty> : (
              <ul className="rows">
                {history.data.map((h) => (
                  <li key={h.id} className="row row-grow history-row">
                    <span className="row-main">{h.action.replace(/[._]/g, " ")}</span>
                    <span className="row-sub">{h.target ?? h.actor}</span>
                    <span className="ts">{now ? istStamp(h.at, now) : ""}</span>
                    {typeof h.details.reason === "string" ? <span className="row-msg">{h.details.reason}</span> : null}
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
    </div>
  );
}
