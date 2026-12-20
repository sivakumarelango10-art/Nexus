"use client";

import { useDeferredValue, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { autonomyAction, istStamp } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import type {
  ApprovalRow, AutonomyEvent, AutonomyOverview, EffectivePolicy,
} from "@/lib/types";
import { useApi } from "@/lib/use-api";

const MODE_LABEL: Record<number, string> = { 1: "1 · Observe", 2: "2 · Analyze", 3: "3 · Assist",
  4: "4 · Controlled", 5: "5 · Full workflow" };
const OP_LABEL: Record<string, string> = { scan: "Scan", ai_analysis: "AI analysis",
  propose_patch: "Prepare patches", branch_push: "Push feature branches",
  open_pr: "Open pull requests", merge: "Merge", create_repo: "Create repositories" };
const OP_SHORT: Record<string, string> = { scan: "Scan", ai_analysis: "AI", propose_patch: "Patch",
  branch_push: "Branch", open_pr: "PR", merge: "Merge", create_repo: "New repo" };
const KIND_LABEL: Record<string, string> = { open_pr: "pull request", merge: "merge",
  create_repo: "new repository" };
const MIN_REASON = 5;

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : "request failed";
}

function ReasonField({ value, onChange, label = "Reason (kept in the audit log)" }: {
  value: string; onChange: (v: string) => void; label?: string;
}) {
  return (
    <input className="search reason" type="text" placeholder={label} aria-label={label}
      maxLength={500} value={value} onChange={(e) => onChange(e.target.value)} />
  );
}

/* ------------------------------------------------------------------ global */
function GlobalForm({ data, onDone }: { data: AutonomyOverview; onDone: (msg: string) => void }) {
  const g = data.global;
  const [mode, setMode] = useState(g.mode);
  const [defaultMode, setDefaultMode] = useState(g.default_mode);
  const [ops, setOps] = useState<Record<string, string>>(g.operations);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const changed = mode !== g.mode || defaultMode !== g.default_mode
    || JSON.stringify(ops) !== JSON.stringify(g.operations);

  async function save() {
    setBusy(true);
    try {
      const clean = Object.fromEntries(Object.entries(ops).filter(([, p]) => p !== "inherit"));
      await autonomyAction({ action: "global", mode, default_mode: defaultMode, operations: clean,
        reason: reason.trim() });
      setReason("");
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
          <select aria-label="Global limit" value={mode} onChange={(e) => setMode(Number(e.target.value))}>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        <label>Default for repositories
          <select aria-label="Default for repositories" value={defaultMode} onChange={(e) => setDefaultMode(Number(e.target.value))}>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        {data.operations.filter((op) => op !== "scan").map((op) => (
          <label key={op}>{OP_LABEL[op] ?? op}
            <select aria-label={`Global: ${OP_LABEL[op] ?? op}`} value={ops[op] ?? "inherit"}
              onChange={(e) => setOps({ ...ops, [op]: e.target.value })}>
              <option value="inherit">As the mode allows</option>
              <option value="approval">Always ask me</option>
              <option value="deny">Never</option>
            </select>
          </label>
        ))}
      </div>
      <div className="triage-form">
        <ReasonField value={reason} onChange={setReason} />
        <button type="button" className="btn btn-sm" onClick={save}
          disabled={busy || !changed || reason.trim().length < MIN_REASON}>Save</button>
      </div>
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
            disabled={busy || reason.trim().length < MIN_REASON}>Confirm</button>
          <button type="button" className="btn btn-sm" disabled={busy}
            onClick={() => setArmed(false)}>Cancel</button>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ approvals */
function ApprovalCard({ row, onDone }: { row: ApprovalRow; onDone: (msg: string) => void }) {
  const now = useNow();
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const why = Array.isArray(row.details.why) ? (row.details.why as string[]) : [];

  async function decide(decision: "approve" | "reject") {
    setBusy(true);
    try {
      const r = await autonomyAction<{ worker_started: boolean }>(
        { action: "decide", id: row.id, decision, reason: reason.trim() });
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
          <ReasonField value={reason} onChange={setReason} />
          <button type="button" className="btn btn-sm btn-resume" onClick={() => decide("approve")}
            disabled={busy || reason.trim().length < MIN_REASON}>Approve</button>
          <button type="button" className="btn btn-sm btn-stop" onClick={() => decide("reject")}
            disabled={busy || reason.trim().length < MIN_REASON}>Reject</button>
        </div>
      ) : row.reason ? <p className="muted">{`${row.decided_by ?? ""}: ${row.reason}`}</p> : null}
      {row.error ? <p className="muted">{`Error: ${row.error}`}</p> : null}
    </li>
  );
}

/* ------------------------------------------------------------------ repository policy */
function PolicyEditor({ policy, data, onDone }: {
  policy: EffectivePolicy; data: AutonomyOverview; onDone: (msg: string) => void;
}) {
  const stored = policy.policy;
  const [mode, setMode] = useState<string>(stored?.mode ? String(stored.mode) : "");
  const [ops, setOps] = useState<Record<string, string>>(stored?.operations ?? {});
  const [cats, setCats] = useState<string[]>(stored?.repair_categories ?? policy.repair_categories);
  const [maxRisk, setMaxRisk] = useState(stored?.max_risk ?? "");
  const [rollback, setRollback] = useState(stored?.rollback ?? "");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function save() {
    setBusy(true);
    try {
      const operations = Object.fromEntries(Object.entries(ops).filter(([, p]) => p !== "inherit"));
      await autonomyAction({ action: "repo", repo: policy.full_name, reason: reason.trim(), fields: {
        mode: mode ? Number(mode) : null, operations, repair_categories: cats,
        max_risk: maxRisk || null, rollback: rollback || null } });
      setReason("");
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
          <select aria-label="Mode" value={mode} onChange={(e) => setMode(e.target.value)}>
            <option value="">Default</option>
            {data.modes.map((m) => <option key={m.mode} value={m.mode}>{MODE_LABEL[m.mode]}</option>)}
          </select>
        </label>
        {["open_pr", "merge", "branch_push", "propose_patch"].map((op) => (
          <label key={op}>{OP_LABEL[op]}
            <select aria-label={OP_LABEL[op]} value={ops[op] ?? "inherit"} onChange={(e) => setOps({ ...ops, [op]: e.target.value })}>
              <option value="inherit">As the mode allows</option>
              <option value="approval">Always ask me</option>
              <option value="deny">Never</option>
            </select>
          </label>
        ))}
        <label>Automatic risk limit
          <select aria-label="Automatic risk limit" value={maxRisk} onChange={(e) => setMaxRisk(e.target.value)}>
            <option value="">Default ({data.defaults.max_risk})</option>
            <option value="low">Low</option>
            <option value="medium">Medium</option>
          </select>
        </label>
        <label>On failure
          <select aria-label="On failure" value={rollback} onChange={(e) => setRollback(e.target.value)}>
            <option value="">Default (delete branch)</option>
            <option value="delete_branch">Delete the NEXUS branch</option>
            <option value="keep_branch">Keep the branch for inspection</option>
          </select>
        </label>
      </div>
      <fieldset className="cat-set">
        <legend>Repaired without asking (mode 4–5)</legend>
        {data.categories.map((c) => (
          <label key={c} className="check">
            <input type="checkbox" checked={cats.includes(c)}
              onChange={(e) => setCats(e.target.checked ? [...cats, c] : cats.filter((x) => x !== c))} />
            {c}
          </label>
        ))}
      </fieldset>
      <p className="muted">{`Limits: ${policy.max_files} files, ${policy.max_lines} lines, `
        + `${policy.max_prs_per_day} PR a day. Writes ${policy.write_authorized
          ? "authorised" : "not authorised (not in NEXUS_WRITE_ALLOWLIST)"}.`}</p>
      <div className="triage-form">
        <ReasonField value={reason} onChange={setReason} />
        <button type="button" className="btn btn-sm" onClick={save}
          disabled={busy || reason.trim().length < MIN_REASON}>Save</button>
        <button type="button" className="btn btn-sm" onClick={reset}
          disabled={busy || !stored || reason.trim().length < MIN_REASON}>Reset to defaults</button>
      </div>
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
  const [selected, setSelected] = useState<string | null>(null);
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
    || r.full_name.includes(deferred)) ?? [];
  const current = overview.data?.repositories.find((r) => r.full_name === selected) ?? null;

  return (
    <div className="grid">
      <p className="action-status span-3" role="status" data-autonomy-message>{message}</p>
      <Panel id="autonomy-global" title="Global autonomy" className="span-2">
        <div className="scroll mid">
          {overview.status === "loading" ? <Skeleton rows={6} /> :
            overview.status === "error" ? <Empty>{`Could not load autonomy settings: ${overview.error}`}</Empty> :
            <GlobalForm key={JSON.stringify(overview.data.global)} data={overview.data} onDone={done} />}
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
                {approvals.data.map((a) => <ApprovalCard key={`${a.id}:${a.status}`} row={a} onDone={done} />)}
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
              <table className="table">
                <thead>
                  <tr><th>Repository</th><th>Mode</th><th>Pull requests</th><th>Merge</th>
                    <th>Writes</th></tr>
                </thead>
                <tbody>
                  {repos.map((r) => (
                    <tr key={r.full_name} aria-selected={selected === r.full_name}
                      className={selected === r.full_name ? "selected" : undefined}>
                      <td><button type="button" className="link-btn"
                        onClick={() => setSelected(r.full_name)}>{r.full_name.split("/")[1]}</button>
                        {r.source !== "default" ? <span className="tag">{r.source === "fixture" ? "fixture" : "policy"}</span> : null}
                      </td>
                      <td>{MODE_LABEL[r.mode]}</td>
                      <td><StatusPill value={r.operations.open_pr?.permission} /></td>
                      <td><StatusPill value={r.operations.merge?.permission} /></td>
                      <td>{r.write_authorized ? "authorised" : "read-only"}</td>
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
            <PolicyEditor key={JSON.stringify(current)} policy={current} data={overview.data} onDone={done} />}
        </div>
      </Panel>
      <Panel id="mode-matrix" title="What each mode allows" className="span-2">
        <div className="scroll">
          {overview.status !== "ok" ? <Skeleton rows={5} /> : (
            <table className="table matrix">
              <thead>
                <tr><th>Mode</th>{overview.data.operations.map((op) => <th key={op} title={OP_LABEL[op]}>{OP_SHORT[op] ?? op}</th>)}</tr>
              </thead>
              <tbody>
                {overview.data.modes.map((m) => (
                  <tr key={m.mode} title={m.summary}>
                    <td>{MODE_LABEL[m.mode]}</td>
                    {overview.data.operations.map((op) => <td key={op}><StatusPill value={m.operations[op]} /></td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </Panel>
      <Panel id="autonomy-history" title="Autonomy history">
        <div className="scroll">
          {history.status === "loading" ? <Skeleton /> :
            history.status === "error" ? <Empty>{`Could not load history: ${history.error}`}</Empty> :
            history.data.length === 0 ? <Empty>No autonomy changes or decisions yet.</Empty> : (
              <ul className="rows">
                {history.data.map((h) => (
                  <li key={h.id} className="row history-row">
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
