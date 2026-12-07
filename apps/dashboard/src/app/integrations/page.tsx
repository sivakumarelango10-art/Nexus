"use client";

import { useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { integrationTest, notificationAction, relativeTime } from "@/lib/api";
import { useNow } from "@/lib/client-stores";
import type { IntegrationHistoryRow, IntegrationsOverview, IntegrationTarget,
  IntegrationTestResult, ProviderStatus } from "@/lib/types";
import { useApi } from "@/lib/use-api";

/** A status is "verified" only from a real test that passed; configuration alone is
 *  "configured", never "connected". */
function lastTest(history: IntegrationHistoryRow[], target: string) {
  const row = history.find((h) => h.action === "integration.test" && h.target === target);
  return row ? { ok: Boolean(row.details?.ok), at: row.at } : null;
}

function TestButton({ target, label, onDone }: {
  target: IntegrationTarget; label: string; onDone: (r: IntegrationTestResult) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function run() {
    setBusy(true);
    setError(null);
    try {
      onDone(await integrationTest(target));
    } catch (e) {
      setError(e instanceof Error ? e.message : "test failed");
    } finally {
      setBusy(false);
    }
  }
  return (
    <span className="test-action">
      <button type="button" className="btn" onClick={run} disabled={busy}
        aria-busy={busy} data-test-target={target}>{busy ? "Testing…" : label}</button>
      <span className="control-error" role="status">{error ?? ""}</span>
    </span>
  );
}

function TestedLine({ test, result, now }: {
  test: { ok: boolean; at: string | null } | null; result: IntegrationTestResult | null;
  now: number | null;
}) {
  const ok = result ? result.ok : test?.ok;
  const at = result ? result.tested_at : test?.at ?? null;
  return (
    <p className="tested" data-tested={ok === undefined ? "never" : ok ? "ok" : "failed"}>
      {ok === undefined ? "Never tested from NEXUS."
        : `Last test ${ok ? "passed" : "failed"} ${now && at ? relativeTime(at, now) : ""}.`}
    </p>
  );
}

function Configure({ command }: { command: string }) {
  return (
    <p className="muted note">Configure in a terminal (secrets go into hidden prompts and the
      Windows Credential Manager, never through this page): <code>{command}</code></p>
  );
}

export default function Integrations() {
  const [refresh, setRefresh] = useState(0);
  const now = useNow();
  const data = useApi<IntegrationsOverview>("/api/integrations", refresh);
  const ai = useApi<{ providers: ProviderStatus[] }>("/api/ai/status", refresh);
  const [results, setResults] = useState<Partial<Record<IntegrationTarget,
    IntegrationTestResult>>>({});
  const [confirmSend, setConfirmSend] = useState(false);
  const [sendState, setSendState] = useState<string>("");
  const done = (r: IntegrationTestResult) => {
    setResults((x) => ({ ...x, [r.target]: r }));
    setRefresh((n) => n + 1);
  };

  const d = data.status === "ok" ? data.data : null;
  const providers = results.ai?.providers ?? (ai.status === "ok" ? ai.data.providers : []);
  const gh = results.github;
  const n = d?.notifications;
  const pending = data.status === "loading" ? <Skeleton rows={5} />
    : <Empty>{`Could not load integrations: ${data.error ?? ""}`}</Empty>;

  async function sendTest() {
    setSendState("sending…");
    try {
      await notificationAction({ action: "test" });
      setSendState("TEST notification recorded; deliveries below update as channels confirm.");
      setRefresh((x) => x + 1);
    } catch {
      setSendState("Could not send the TEST notification. Run `uv run nexus notify check` in a terminal to see why.");
    } finally {
      setConfirmSend(false);
    }
  }

  return (
    <div className="grid">
      <Panel id="integration-ai" title="AI providers" className="span-2" index={0}
        actions={<TestButton target="ai" label="Test providers" onDone={done} />}>
        <div className="scroll mid">
        {!d ? pending : ai.status === "loading" && !results.ai ? <Skeleton rows={5} /> : <>
        <TestedLine test={lastTest(d.history, "ai")} result={results.ai ?? null} now={now} />
        <table className="table">
            <thead><tr><th>Provider</th><th>State</th><th>Quota group</th>
              <th className="right">Models</th><th>Note</th></tr></thead>
            <tbody>
              {providers.map((p, i) => (
                <tr key={`${p.provider}-${p.quota_group ?? i}`}>
                  <td>{p.provider}</td>
                  <td><StatusPill value={!p.configured ? "not_configured" : p.healthy ? "healthy"
                    : "unreachable"} /></td>
                  <td>{p.quota_group ?? "—"}</td>
                  <td className="right num">{p.models ?? "—"}</td>
                  <td className="muted">{p.cooldown_s ? `cooling down ${Math.round(p.cooldown_s)}s`
                    : p.error ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        <p className="muted note">Private repository content goes only to the local Ollama model
          unless the repository is listed in NEXUS_CLOUD_AI_ALLOWED_REPOS. Cooldowns are per
          provider; NEXUS never rotates keys to get around a quota.</p>
        <Configure command={d.ai.configure} />
        </>}
        </div>
      </Panel>

      <Panel id="integration-github" title="GitHub" index={1}
        actions={<TestButton target="github" label="Test connection" onDone={done} />}>
        <div className="scroll mid">
        {!d ? pending : <>
        <TestedLine test={lastTest(d.history, "github")} result={gh ?? null} now={now} />
        <dl className="facts compact">
          <dt>Auth setting</dt><dd>{d.github.auth_mode_setting}</dd>
          {gh ? <>
            <dt>Credential</dt><dd>{gh.mode}{gh.authenticated ? ` · signed in as ${gh.login}` : ""}</dd>
            <dt>Rate limit</dt><dd className="num">{gh.ok ? `${gh.remaining} / ${gh.limit} left`
              : gh.error ?? "—"}</dd>
          </> : null}
          <dt>Last discovery</dt><dd>{d.github.last_discovery
            ? `#${d.github.last_discovery.id} ${d.github.last_discovery.status} · ${
              d.github.last_discovery.repos_seen} repositories · ${now && d.github.last_discovery
              .started_at ? relativeTime(d.github.last_discovery.started_at, now) : ""}` : "never"}</dd>
          <dt>Access</dt><dd>{d.github.write_access}</dd>
        </dl>
        <Configure command={d.github.configure} />
        </>}
        </div>
      </Panel>

      <Panel id="integration-notifications" title="Notifications" className="span-2" index={2}
        actions={confirmSend ? (
          <span className="test-action">
            <button type="button" className="btn" onClick={sendTest}>Send now</button>
            <button type="button" className="btn" onClick={() => setConfirmSend(false)}>Cancel</button>
          </span>
        ) : (
          <button type="button" className="btn" onClick={() => setConfirmSend(true)}>
            Send TEST notification…</button>
        )}>
        {confirmSend ? <p className="warn-line" role="alert">This sends a real message titled
          “NEXUS TEST notification” to every enabled channel (desktop, email, Telegram).</p> : null}
        <p className="muted" role="status">{sendState}</p>
        <div className="scroll mid">
        {!d || !n ? pending : <>
        {n.problems.length ? (
          <ul className="problems">{n.problems.map((p) => <li key={p}>{p}</li>)}</ul>
        ) : null}
        <table className="table">
          <thead><tr><th>Channel</th><th>Configured</th><th>Last delivery</th>
            <th>Receipt</th><th>Owner confirmed arrival</th></tr></thead>
          <tbody>
            {(["desktop", "email", "telegram"] as const).map((c) => {
              const r = n.last_delivery[c];
              const arrived = n.confirmed_arrival[c];
              return (
                <tr key={c} data-channel={c}>
                  <td>{c}</td>
                  <td><StatusPill value={n.channels[c] ? "configured" : "not_configured"} /></td>
                  <td>{r ? <StatusPill value={r.status} /> : "—"}</td>
                  <td className="muted">{r ? `${r.title} · ${r.attempts} attempt${r.attempts === 1
                    ? "" : "s"}${r.delivered_at && now ? ` · ${relativeTime(r.delivered_at, now)}`
                    : ""}${r.error ? ` · ${r.error}` : ""}` : "no delivery yet"}</td>
                  <td>{arrived && now ? relativeTime(arrived, now) : "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        <p className="muted note">Telegram receives {n.telegram_min_severity} and above. A
          channel counts as working only when its delivery was sent and the owner confirmed the
          message arrived.</p>
        <Configure command={n.configure} />
        </>}
        </div>
      </Panel>

      <Panel id="integration-platform" title="Platform services" index={3}
        actions={<TestButton target="platform" label="Run live checks" onDone={done} />}>
        <div className="scroll mid">
        {!d ? pending : <>
        <TestedLine test={lastTest(d.history, "platform")} result={results.platform ?? null}
          now={now} />
        <ul className="rows">
          {(results.platform?.checks ?? d.platform.checks).map((c) => (
            <li key={c.name} className="row check-row" data-check={c.name}>
              <StatusPill value={c.status} />
              <span className="row-main">{c.name}</span>
              <span className="row-sub" title={c.summary}>{c.summary}</span>
            </li>
          ))}
        </ul>
        <Configure command={d.platform.configure} />
        </>}
        </div>
      </Panel>

      <Panel id="integration-history" title="Test history (audit receipts)" className="span-3"
        index={4}>
        <div className="scroll">
        {!d ? pending : d.history.length === 0 ? <Empty>No integration tests recorded yet.</Empty> : (
          <ul className="rows">
            {d.history.map((h) => (
              <li key={h.id} className="row">
                <StatusPill value={h.action === "notify.test_arrival"
                  ? (h.details?.arrived ? "arrived" : "failed")
                  : h.details?.ok ? "ok" : "failed"} />
                <span className="row-main">{`${h.target ?? ""} · ${h.action}`}</span>
                <span className="row-sub num">audit #{h.id}</span>
                <span className="ts">{now && h.at ? relativeTime(h.at, now) : ""}</span>
              </li>
            ))}
          </ul>
        )}
        </div>
      </Panel>
    </div>
  );
}
