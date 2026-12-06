"use client";

import { useDeferredValue, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { triageFinding, type TriageStatus } from "@/lib/api";
import type { Finding, Repository, ScanRow } from "@/lib/types";
import { useApi } from "@/lib/use-api";

const CATEGORY_LABELS: [string, string][] = [["install", "Install"], ["lint", "Lint"],
  ["typecheck", "Type check"], ["test", "Tests"], ["build", "Build"], ["security", "Security"]];

/** What the latest scan actually covered: a partial scan never reads as a clean bill. */
function ScanCoverage({ scan }: { scan: ScanRow | undefined }) {
  if (!scan) return <p className="note muted">Not scanned yet.</p>;
  const sum = scan.summary ?? {};
  const result = scan.status === "running" ? sum.phase ?? "running"
    : sum.result ?? (scan.status === "succeeded" ? "complete" : scan.status);
  const checks = sum.checks;
  return (
    <div className="scan-coverage" data-scan-result={result}>
      <div className="scan-verdict">
        <StatusPill value={result} />
        <span className="num">{sum.coverage !== undefined ? `${Math.round(sum.coverage * 100)}% coverage`
          : "coverage unknown"}</span>
        <span>{`confidence ${sum.confidence ?? "unknown"}`}</span>
        <span className="num">{scan.health_score !== null ? `health ${scan.health_score}`
          : "health not scored"}</span>
      </div>
      {checks ? (
        <p className="note muted">{`${checks.completed} of ${checks.applicable} checks completed`
          + (checks.skipped ? ` · ${checks.skipped} skipped` : "")
          + (checks.timed_out ? ` · ${checks.timed_out} timed out` : "")
          + (checks.failed_prerequisites.length
            ? ` · setup failed: ${checks.failed_prerequisites.join(", ")}` : "")}</p>
      ) : null}
      {sum.categories ? (
        <ul className="check-grid" aria-label="Checks by category">
          {CATEGORY_LABELS.map(([key, label]) => (
            <li key={key}><span>{label}</span><StatusPill value={sum.categories?.[key]} /></li>
          ))}
        </ul>
      ) : null}
      {scan.error ? <p className="note muted">{scan.error}</p> : null}
    </div>
  );
}

/** Dismiss a finding as a false positive or an accepted risk. A reason is required and kept in
 *  the audit log; the decision carries to later scans and the finding stops counting. */
function TriageForm({ finding, onDone }: { finding: Finding; onDone: (msg: string) => void }) {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<TriageStatus>("false_positive");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  if (!open) {
    return <button type="button" className="btn btn-sm triage-open" onClick={() => setOpen(true)}
      aria-label={`Dismiss finding ${finding.rule} in ${finding.path ?? "repository"}`}>Dismiss…</button>;
  }
  async function submit() {
    setBusy(true);
    try {
      await triageFinding(finding.id, status, reason.trim());
      onDone(`Marked ${finding.rule} as ${status === "false_positive" ? "a false positive"
        : "an accepted risk"}. It no longer counts toward health.`);
    } catch (err) {
      const code = (err as { status?: number }).status;
      onDone(code === 400 ? "Not saved: give a reason of at least 5 characters."
        : "Not saved. Check that the NEXUS API is running and the token is set.");
    } finally {
      setBusy(false);
      setOpen(false);
    }
  }
  return (
    <div className="triage-form" role="group" aria-label={`Dismiss ${finding.rule}`}>
      <select value={status} aria-label="Dismiss as"
        onChange={(e) => setStatus(e.target.value as TriageStatus)}>
        <option value="false_positive">False positive</option>
        <option value="accepted_risk">Accepted risk</option>
      </select>
      <input className="search" type="text" placeholder="Reason (kept in the audit log)"
        aria-label="Reason" maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
      <button type="button" className="btn btn-sm" disabled={busy || reason.trim().length < 5}
        onClick={submit}>Confirm</button>
      <button type="button" className="btn btn-sm" disabled={busy}
        onClick={() => setOpen(false)}>Cancel</button>
    </div>
  );
}

export default function Repositories() {
  const repos = useApi<Repository[]>("/api/repositories");
  const [query, setQuery] = useState("");
  const deferred = useDeferredValue(query.trim().toLowerCase());
  const [selected, setSelected] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [triageMessage, setTriageMessage] = useState("");
  const findings = useApi<Finding[]>(selected ? `/api/repositories/${selected}/findings?min_confidence=smell` : null,
    revision);
  const scans = useApi<ScanRow[]>(selected ? `/api/repositories/${selected}/scans?limit=1` : null, revision);
  const latest = scans.data?.[0];
  const incomplete = latest !== undefined && latest.status !== "succeeded";
  const rows = repos.data?.filter((r) => !deferred || r.full_name.toLowerCase().includes(deferred) ||
    r.category.includes(deferred)) ?? [];

  return (
    <div className="grid">
      <Panel id="repo-explorer" title="Repository explorer" className="span-2"
        actions={<input className="search" type="search" placeholder="Filter repositories"
          aria-label="Filter repositories" value={query}
          onChange={(e) => setQuery(e.target.value)} />}>
        <div className="scroll tall">
          {repos.status === "loading" ? <Skeleton rows={10} /> :
            repos.status === "error" ? <Empty>{`Could not load repositories: ${repos.error}`}</Empty> :
            rows.length === 0 ? <Empty>No repositories match.</Empty> : (
              <table className="table">
                <thead>
                  <tr><th>Repository</th><th>Category</th><th>Language</th><th>Class</th>
                    <th className="right">PRs</th><th className="right">Issues</th></tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.id} aria-selected={selected === r.full_name}
                      className={selected === r.full_name ? "selected" : undefined}>
                      <td>
                        <button type="button" className="link-btn"
                          onClick={() => { setSelected(r.full_name); setTriageMessage(""); }}>{r.name}</button>
                        {r.visibility === "private" ? <span className="tag">private</span> : null}
                      </td>
                      <td>{r.category.replace(/_/g, " ")}</td>
                      <td>{r.primary_language ?? "—"}</td>
                      <td><StatusPill value={r.effective_class} /></td>
                      <td className="right num">{r.open_pr_count ?? "—"}</td>
                      <td className="right num">{r.open_issues ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
      </Panel>
      <Panel id="repo-health" title={selected ? `Findings · ${selected.split("/")[1]}` : "Findings"}>
        {selected && scans.status === "ok" ? <ScanCoverage scan={latest} /> : null}
        {selected ? <p className="action-status" role="status">{triageMessage}</p> : null}
        <div className="scroll tall">
          {!selected ? <Empty>Select a repository to see its latest scan findings.</Empty> :
            findings.status === "loading" ? <Skeleton /> :
            findings.status === "error" ? <Empty>{`Could not load findings: ${findings.error}`}</Empty> :
            findings.data.length === 0 ? <Empty>{incomplete
              ? "No findings recorded, but the latest scan was incomplete: this is not a clean result."
              : "No open findings in the latest scan."}</Empty> : (
              <ul className="rows">
                {findings.data.map((f) => (
                  <li key={f.id} className="row finding">
                    <StatusPill value={f.confidence} />
                    <span className="row-main">{f.tool} {f.rule}</span>
                    <span className="row-sub">{f.path ?? "—"}{f.line ? `:${f.line}` : ""}</span>
                    <span className="row-msg">{f.message}</span>
                    {f.evidence ? <span className="row-msg muted">{`evidence: ${f.evidence}`}</span> : null}
                    <TriageForm finding={f} onDone={(msg) => { setTriageMessage(msg);
                      setRevision((r) => r + 1); }} />
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
    </div>
  );
}
