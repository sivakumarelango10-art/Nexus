"use client";

import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import type { ProviderStatus } from "@/lib/types";
import { useApi } from "@/lib/use-api";

export default function Providers() {
  const status = useApi<{ providers: ProviderStatus[] }>("/api/ai/status");
  return (
    <div className="grid">
      <Panel id="providers" title="AI providers" className="span-3">
        <div className="scroll tall">
          {status.status === "loading" ? <Skeleton rows={4} /> :
            status.status === "error" ? <Empty>{`Could not load provider status: ${status.error}`}</Empty> : (
              <table className="table">
                <thead><tr><th>Provider</th><th>State</th><th>Quota group</th>
                  <th className="right">Models</th><th>Note</th></tr></thead>
                <tbody>
                  {status.data.providers.map((p, i) => (
                    <tr key={`${p.provider}-${p.quota_group ?? i}`}>
                      <td>{p.provider}</td>
                      <td><StatusPill value={!p.configured ? "not_configured" : p.healthy ? "healthy" :
                        "unreachable"} /></td>
                      <td>{p.quota_group ?? "—"}</td>
                      <td className="right num">{p.models ?? "—"}</td>
                      <td className="muted">{!p.configured ? "Add keys to .env or `nexus keys set`" :
                        p.cooldown_s ? `cooling down ${Math.round(p.cooldown_s)}s` : p.error ?? ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          <p className="muted note">Private repository content is only sent to the local Ollama
            model unless the repository is listed in NEXUS_CLOUD_AI_ALLOWED_REPOS.</p>
        </div>
      </Panel>
    </div>
  );
}
