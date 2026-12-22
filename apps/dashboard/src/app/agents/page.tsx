"use client";

import { useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { hasReason, ReasonField } from "@/components/ReasonField";
import { StatusPill } from "@/components/StatusPill";
import { agentAction, istStamp } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import { useLive } from "@/lib/live";
import { revealPanel } from "@/lib/reveal";
import type { AgentGoalDetail, AgentRoleRow, AgentsOverview } from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { useQueryId } from "@/lib/use-query-param";

const KIND_LABEL: Record<string, string> = { repo_review: "Repository review", repair: "Repair" };

function RoleCard({ role, now }: { role: AgentRoleRow; now: number | null }) {
  return (
    <li className="agent-card" data-agent-role={role.role} data-agent-busy={role.state}>
      <div className="agent-card-head">
        <strong>{role.title}</strong>
        <StatusPill value={role.state} />
      </div>
      <p className="muted agent-desc">{role.description}</p>
      <p className="row-sub num" data-mask={role.task ? "" : undefined}>
        {role.task
          ? `${role.task.step} · goal #${role.task.goal_id} · ${role.task.target ?? "—"} · ` +
            `${now ? istStamp(role.task.since, now) : ""}`
          : `${role.completed} task(s) completed`}
      </p>
    </li>
  );
}

function StartGoal({ onDone }: { onDone: (msg: string) => void }) {
  const repos = useApi<{ full_name: string }[]>("/api/repositories");
  const [kind, setKind] = useState<"repo_review" | "repair">("repo_review");
  const [repository, setRepository] = useState("");
  const [rescan, setRescan] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    setBusy(true);
    try {
      const out = await agentAction<{ goal_id: number; created: boolean }>(
        { action: "start", kind, repository, rescan, reason: reason.trim() });
      onDone(out.created ? `Goal #${out.goal_id} started.`
        : `Goal #${out.goal_id} is already doing this.`);
      setReason("");
    } catch (err) {
      onDone(`Could not start: ${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="form-grid">
      <label>Goal
        <select aria-label="Goal" value={kind}
          onChange={(e) => setKind(e.target.value as "repo_review" | "repair")}>
          <option value="repo_review">Repository review</option>
          <option value="repair">Repair the next finding</option>
        </select>
      </label>
      <label>Repository
        <select aria-label="Repository" value={repository}
          onChange={(e) => setRepository(e.target.value)}>
          <option value="">Choose…</option>
          {(repos.data ?? []).map((r) => <option key={r.full_name} value={r.full_name}>
            {r.full_name.split("/")[1]}</option>)}
        </select>
      </label>
      {kind === "repo_review" ? (
        <label className="check">
          <input type="checkbox" checked={rescan} onChange={(e) => setRescan(e.target.checked)} />
          Scan again even if a recent scan exists
        </label>
      ) : null}
      {repos.status === "error" ? <p className="field-error span-all" role="alert">
        {`Repositories did not load: ${repos.error}`}</p> : null}
      <ReasonField label="Reason for the goal" value={reason} onChange={setReason} />
      <button type="button" className="btn btn-primary" disabled={busy || !repository
        || !hasReason(reason)} onClick={submit}>Start goal</button>
      <p className="muted span-all">Repairs follow the autonomy policy: real repositories get
        local proposals or approval requests, never unapproved writes.</p>
    </div>
  );
}

function GoalDetail({ id, rev, onDone }: { id: number; rev: unknown;
  onDone: (msg: string) => void }) {
  const goal = useApi<AgentGoalDetail>(`/api/agents/goals/${id}`, rev);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  if (goal.status === "loading") return <Skeleton />;
  if (goal.status === "error") return <Empty>{`Could not load goal: ${goal.error}`}</Empty>;
  const g = goal.data;
  const active = g.status === "planned" || g.status === "running";

  async function cancel() {
    setBusy(true);
    try {
      await agentAction({ action: "cancel", id, reason: reason.trim() });
      onDone(`Cancellation of goal #${id} requested.`);
    } catch (err) {
      onDone(`Could not cancel: ${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="detail" data-goal-id={g.id} data-goal-status={g.status}>
      <p>
        <StatusPill value={g.status} /> {KIND_LABEL[g.kind] ?? g.kind} of <strong>{g.target}</strong>
        {" "}· AI calls <span className="num">{g.ai_calls_used}/{g.ai_calls_budget}</span>
        {g.summary.result ? <> · result <StatusPill value={String(g.summary.result)} /></> : null}
      </p>
      {g.error ? <p className="muted">{g.error}</p> : null}
      <h3 className="sub">Tasks</h3>
      <ol className="task-chain">
        {g.tasks.map((t) => (
          <li key={t.id} data-task-status={t.status}>
            <StatusPill value={t.status} />
            <span><strong>{t.role}</strong> · {t.step}</span>
            <span className="row-sub num">#{t.id}{t.depends_on.length ? ` after #${t.depends_on.join(", #")}` : ""}
              {t.attempts > 1 ? ` · attempt ${t.attempts}` : ""}</span>
            {t.error ? <span className="row-sub">{t.error}</span> : null}
          </li>
        ))}
      </ol>
      <h3 className="sub">Messages</h3>
      {g.messages.length === 0 ? <Empty>No messages yet.</Empty> : (
        <ul className="rows">
          {g.messages.map((m) => (
            <li key={m.id} className="agent-msg">
              <details>
                <summary><strong>{m.type}</strong> <span className="muted">{m.from} → {m.to === "*" ? "all" : m.to}</span></summary>
                <pre className="diff">{JSON.stringify(m.payload, null, 2)}</pre>
              </details>
            </li>
          ))}
        </ul>
      )}
      {active ? (
        <div className="triage-form" role="group" aria-label={`Cancel goal ${g.id}`}>
          <ReasonField label="Reason to cancel" value={reason} onChange={setReason} />
          <button type="button" className="btn danger" disabled={busy || !hasReason(reason)
            || g.cancel_requested} onClick={cancel}>
            {g.cancel_requested ? "Cancelling…" : "Cancel goal"}</button>
        </div>
      ) : null}
    </div>
  );
}

export default function Agents() {
  const { state } = useLive();
  const now = useNow();
  const [rev, setRev] = useState(0);
  const [message, setMessage] = useState("");
  const [open, setOpen] = useQueryId("goal");
  const live = state?.agents;
  const overview = useApi<AgentsOverview>("/api/agents",
    `${rev}:${live?.running_tasks}:${live?.goals[0]?.status}:${live?.goals[0]?.id}`);
  const data = overview.data ?? live ?? null;
  const selected = open ?? data?.goals[0]?.id ?? null;

  function done(msg: string) {
    setMessage(msg);
    setRev((r) => r + 1);
  }

  return (
    <div className="grid">
      <p className="action-status span-3" role="status" data-agents-message>{message}</p>
      <Panel id="agent-roles" title="Agents" className="span-2"
        actions={<span className="muted num">{data ? `${data.running_tasks} running · ` +
          `${data.active_goals} active goal(s)` : ""}</span>}>
        <div className="scroll mid" tabIndex={0} role="region" aria-label="Agent roles">
          {!data ? (overview.status === "error"
            ? <Empty>{`Could not load agents: ${overview.error}`}</Empty> : <Skeleton />) : (
            <ul className="agent-grid">
              {data.roles.map((r) => <RoleCard key={r.role} role={r} now={now} />)}
            </ul>
          )}
        </div>
      </Panel>
      <Panel id="agent-start" title="Start a goal">
        <StartGoal onDone={done} />
      </Panel>
      <Panel id="agent-goals" title="Goals">
        <div className="scroll mid">
          {!data ? (overview.status === "error" ? <Empty>Goals did not load.</Empty> : <Skeleton />)
            : data.goals.length === 0 ? <Empty>No goals yet.</Empty> : (
            <ul className="rows">
              {data.goals.map((g) => (
                <li key={g.id} className="row goal-row" data-goal-row={g.id}
                  data-selected={g.id === selected || undefined}>
                  <StatusPill value={g.status} />
                  <button type="button" className="link-btn row-main" aria-pressed={g.id === selected}
                    onClick={() => { setOpen(g.id); revealPanel("agent-goal"); }}>#{g.id} {KIND_LABEL[g.kind] ?? g.kind}</button>
                  <span className="row-sub">{g.target?.split("/")[1] ?? "—"}
                    {g.summary.result ? ` · ${String(g.summary.result).replace(/_/g, " ")}` : ""}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </Panel>
      <Panel id="agent-goal" title={selected ? `Goal #${selected}` : "Goal"} className="span-2">
        <div className="scroll tall">
          {selected === null ? <Empty>Start a goal to see its tasks and messages.</Empty>
            : <GoalDetail id={selected} rev={`${rev}:${overview.data?.running_tasks}`}
              onDone={done} />}
        </div>
      </Panel>
    </div>
  );
}
