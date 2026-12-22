"use client";

import Link from "next/link";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { useLive } from "@/lib/live";
import { useApi } from "@/lib/use-api";

interface Policy {
  write_scope: string[];
  auto_merge: boolean;
  max_prs_per_day: number;
  max_new_repos_per_week: number;
  new_repo_visibility: string;
  sandbox: { cpus: number; memory: string; timeout_s: number };
  stop: boolean;
}

export default function Security() {
  const { state } = useLive();
  const audit = useApi<{ ok: boolean; entries: number; reason: string | null }>(
    "/api/audit/verify", state?.jobs[0]?.updated_at);
  const policy = useApi<Policy>("/api/policy", state?.stop);
  return (
    <div className="grid">
      <Panel id="audit" title="Audit chain">
        {audit.status === "loading" ? <Skeleton rows={2} /> :
          audit.status === "error" ? <Empty>{`Could not verify: ${audit.error}`}</Empty> : (
            <div className="detail">
              <StatusPill value={audit.data.ok ? "verified" : "broken"} />
              <p><span className="num">{audit.data.entries}</span> hash-chained entries
                {audit.data.reason ? ` — ${audit.data.reason}` : ""}</p>
            </div>
          )}
      </Panel>
      <Panel id="policy" title="Autonomy policy" className="span-2">
        {policy.status === "loading" ? <Skeleton rows={4} /> :
          policy.status === "error" ? <Empty>{`Could not load policy: ${policy.error}`}</Empty> : (
            <dl className="facts">
              <dt>Write scope</dt><dd>{policy.data.write_scope.join(", ")
                || <>None: no repository is listed in <code>NEXUS_WRITE_ALLOWLIST</code></>}</dd>
              <dt>Automatic merge</dt><dd>{policy.data.auto_merge ? "private fixture only: low-risk, verified, SHA-pinned; real repositories need your approval" : "disabled: every merge needs your approval"}</dd>
              <dt>Autonomy modes</dt><dd><Link href="/autonomy">Autonomy &amp; approvals</Link></dd>
              <dt>Daily PR cap</dt><dd className="num">{policy.data.max_prs_per_day}</dd>
              <dt>New repositories</dt><dd>{policy.data.max_new_repos_per_week}/week, {policy.data.new_repo_visibility}</dd>
              <dt>Sandbox</dt><dd>{policy.data.sandbox.cpus} CPU · {policy.data.sandbox.memory} · {policy.data.sandbox.timeout_s}s, no network for code</dd>
              <dt>Emergency stop</dt><dd><StatusPill value={policy.data.stop ? "stopped" : "armed"} /></dd>
            </dl>
          )}
      </Panel>
    </div>
  );
}
