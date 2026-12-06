"use client";

import { useState } from "react";
import { Empty, JobList, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { useLive } from "@/lib/live";
import { useApi } from "@/lib/use-api";

interface RepairDetail {
  id: number;
  status: string;
  risk_tier: string | null;
  risk_reasons: string[];
  explanation: string | null;
  diff: string | null;
  pr_url: string | null;
  merge_sha: string | null;
  gate: { reasons?: string[] };
  model: string | null;
  error: string | null;
}

export default function Tasks() {
  const { state } = useLive();
  const latestRepair = state?.repairs[0]?.id ?? 0;
  const repairs = useApi<RepairDetail[]>("/api/repairs", latestRepair);
  const [open, setOpen] = useState<number | null>(null);
  const detail = repairs.data?.find((r) => r.id === open) ?? repairs.data?.[0] ?? null;

  return (
    <div className="grid">
      <Panel id="queue" title="Job queue" className="span-2"
        actions={<span className="muted num">{state ? Object.entries(state.queue)
          .map(([k, v]) => `${k} ${v}`).join(" · ") || "empty" : ""}</span>}>
        <div className="scroll">{state ? <JobList jobs={state.jobs} /> : <Skeleton />}</div>
      </Panel>
      <Panel id="repair-jobs" title="Repair jobs">
        <div className="scroll">
          {repairs.status === "loading" ? <Skeleton /> :
            repairs.status === "error" ? <Empty>{`Could not load repairs: ${repairs.error}`}</Empty> :
            repairs.data.length === 0 ? <Empty>No repair jobs yet.</Empty> : (
              <ul className="rows">
                {repairs.data.map((r) => (
                  <li key={r.id} className="row">
                    <StatusPill value={r.status} />
                    <button type="button" className="link-btn row-main"
                      onClick={() => setOpen(r.id)}>Repair #{r.id}</button>
                    <span className="row-sub">risk {r.risk_tier ?? "—"} · {r.model ?? "—"}</span>
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
      <Panel id="repair-detail" title={detail ? `Repair #${detail.id}` : "Repair detail"}
        className="span-3">
        <div className="scroll tall">
          {!detail ? <Empty>Select a repair to inspect its patch and merge-gate decision.</Empty> : (
            <div className="detail">
              <p>{detail.explanation ?? detail.error ?? "—"}</p>
              <p className="muted">Risk: {detail.risk_tier ?? "—"} — {detail.risk_reasons.join("; ")}</p>
              {detail.gate.reasons?.length ? (
                <ul className="gate">{detail.gate.reasons.map((g) => <li key={g}>{g}</li>)}</ul>
              ) : null}
              {detail.pr_url ? <a href={detail.pr_url} target="_blank" rel="noreferrer">Open pull request</a> : null}
              {detail.diff ? <pre className="diff" tabIndex={0} aria-label="Patch">{detail.diff}</pre> : null}
            </div>
          )}
        </div>
      </Panel>
    </div>
  );
}
