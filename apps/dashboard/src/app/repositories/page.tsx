"use client";

import { useDeferredValue, useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import type { Finding, Repository } from "@/lib/types";
import { useApi } from "@/lib/use-api";

export default function Repositories() {
  const repos = useApi<Repository[]>("/api/repositories");
  const [query, setQuery] = useState("");
  const deferred = useDeferredValue(query.trim().toLowerCase());
  const [selected, setSelected] = useState<string | null>(null);
  const findings = useApi<Finding[]>(selected ? `/api/repositories/${selected}/findings?min_confidence=smell` : null);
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
                          onClick={() => setSelected(r.full_name)}>{r.name}</button>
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
        <div className="scroll tall">
          {!selected ? <Empty>Select a repository to see its latest scan findings.</Empty> :
            findings.status === "loading" ? <Skeleton /> :
            findings.status === "error" ? <Empty>{`Could not load findings: ${findings.error}`}</Empty> :
            findings.data.length === 0 ? <Empty>No open findings in the latest scan.</Empty> : (
              <ul className="rows">
                {findings.data.map((f) => (
                  <li key={f.id} className="row finding">
                    <StatusPill value={f.confidence} />
                    <span className="row-main">{f.tool} {f.rule}</span>
                    <span className="row-sub">{f.path ?? "—"}{f.line ? `:${f.line}` : ""}</span>
                    <span className="row-msg">{f.message}</span>
                  </li>
                ))}
              </ul>
            )}
        </div>
      </Panel>
    </div>
  );
}
