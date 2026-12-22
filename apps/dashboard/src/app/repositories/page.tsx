"use client";

import { useDeferredValue, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { hasReason, ReasonField } from "@/components/ReasonField";
import { StatusPill } from "@/components/StatusPill";
import { triageFinding, type TriageStatus } from "@/lib/api";
import { revealPanel } from "@/lib/reveal";
import type { Finding, Repository, ScanRow } from "@/lib/types";
import { useApi } from "@/lib/use-api";
import { useQueryParam, useQueryRepo } from "@/lib/use-query-param";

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
  const [error, setError] = useState<string | null>(null);
  if (!open) {
    return <button type="button" className="btn btn-sm triage-open" onClick={() => setOpen(true)}
      aria-label={`Dismiss finding ${finding.rule} in ${finding.path ?? "repository"}`}>Dismiss…</button>;
  }
  async function submit() {
    setBusy(true);
    setError(null);
    try {
      await triageFinding(finding.id, status, reason.trim());
      onDone(`Marked ${finding.rule} as ${status === "false_positive" ? "a false positive"
        : "an accepted risk"}. It no longer counts toward health.`);
      setOpen(false);
    } catch (err) { // keep the form and the typed reason, so nothing has to be written twice
      setError(`Not saved: ${err instanceof Error ? err.message : "request failed"}`);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="triage-form" role="group" aria-label={`Dismiss ${finding.rule}`}>
      <select value={status} aria-label="Dismiss as"
        onChange={(e) => setStatus(e.target.value as TriageStatus)}>
        <option value="false_positive">False positive</option>
        <option value="accepted_risk">Accepted risk</option>
      </select>
      <ReasonField label="Reason" value={reason} onChange={setReason} />
      <button type="button" className="btn btn-primary btn-sm" disabled={busy || !hasReason(reason)}
        onClick={submit}>Confirm</button>
      <button type="button" className="btn btn-sm" disabled={busy}
        onClick={() => { setOpen(false); setError(null); }}>Cancel</button>
      {error ? <p className="field-error" role="alert">{error}</p> : null}
    </div>
  );
}

type SortKey = "name" | "category" | "primary_language" | "effective_class" | "open_pr_count"
  | "open_issues";
const COLUMNS: { key: SortKey; label: string; number?: true }[] = [
  { key: "name", label: "Repository" }, { key: "category", label: "Category" },
  { key: "primary_language", label: "Language" }, { key: "effective_class", label: "Class" },
  { key: "open_pr_count", label: "PRs", number: true },
  { key: "open_issues", label: "Issues", number: true }];

/** Text A to Z, numbers largest first; unknown values always last. */
function sorted(rows: Repository[], key: SortKey, reversed: boolean): Repository[] {
  const flip = reversed ? -1 : 1;
  return [...rows].sort((a, b) => {
    const [x, y] = [a[key], b[key]];
    if (x === null || x === undefined) return y === null || y === undefined ? 0 : 1;
    if (y === null || y === undefined) return -1;
    return flip * (typeof x === "number" && typeof y === "number" ? y - x
      : String(x).localeCompare(String(y)));
  });
}

export default function Repositories() {
  const repos = useApi<Repository[]>("/api/repositories");
  const [param, setParam] = useQueryParam("q");
  const query = param ?? "";
  const setQuery = (value: string) => setParam(value || null);
  const [sort, setSort] = useState<{ key: SortKey; reversed: boolean } | null>(null);
  const deferred = useDeferredValue(query.trim().toLowerCase());
  const [selected, setSelected] = useQueryRepo("repo");
  const [revision, setRevision] = useState(0);
  const [triageMessage, setTriageMessage] = useState("");
  const findings = useApi<Finding[]>(selected ? `/api/repositories/${selected}/findings?min_confidence=smell` : null,
    revision);
  const scans = useApi<ScanRow[]>(selected ? `/api/repositories/${selected}/scans?limit=1` : null, revision);
  const latest = scans.data?.[0];
  const incomplete = latest !== undefined && latest.status !== "succeeded";
  const matching = repos.data?.filter((r) => !deferred || r.full_name.toLowerCase().includes(deferred)
    || r.category.replace(/_/g, " ").includes(deferred.replace(/_/g, " "))) ?? [];
  const rows = sort ? sorted(matching, sort.key, sort.reversed) : matching;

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
              <table className="table stack repo-table">
                <thead>
                  <tr>{COLUMNS.map(({ key, label, number }) => (
                    <th key={key} className={number ? "right" : undefined} aria-sort={sort?.key !== key
                      ? undefined : sort.reversed === Boolean(number) ? "ascending" : "descending"}>
                      <button type="button" className="sort" onClick={() => setSort({ key,
                        reversed: sort?.key === key && !sort.reversed })}>{label}</button></th>
                  ))}</tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.id} className={selected === r.full_name ? "selected" : undefined}>
                      <td>
                        <button type="button" className="link-btn" aria-pressed={selected === r.full_name}
                          onClick={() => { setSelected(r.full_name); setTriageMessage("");
                            revealPanel("repo-health"); }}>{r.name}</button>
                        {r.visibility === "private" ? <span className="tag">private</span> : null}
                      </td>
                      <td data-label="Category">{r.category.replace(/_/g, " ")}</td>
                      <td data-label="Language">{r.primary_language ?? "—"}</td>
                      <td data-label="Class"><StatusPill value={r.effective_class} /></td>
                      <td className="right num" data-label="PRs">{r.open_pr_count ?? "—"}</td>
                      <td className="right num" data-label="Issues">{r.open_issues ?? "—"}</td>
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
