"use client";

import { useState } from "react";
import { Empty, Skeleton } from "@/components/Lists";
import { Panel } from "@/components/Panel";
import { StatusPill } from "@/components/StatusPill";
import { integrationTest, notificationAction, istStamp } from "@/lib/api";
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

function TestButton({ target, label, onDone, onError }: {
  target: IntegrationTarget; label: string; onDone: (r: IntegrationTestResult) => void;
  onError: (target: IntegrationTarget, message: string | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  async function run() {
    setBusy(true);
    onError(target, null);
    try {
      onDone(await integrationTest(target));
    } catch (e) {
      onError(target, e instanceof Error ? e.message : "the request failed");
    } finally {
      setBusy(false);
    }
  }
  return (
    <button type="button" className="btn" onClick={run} disabled={busy}
      aria-busy={busy} data-test-target={target}>{busy ? "Testing…" : label}</button>
  );
}

function TestError({ message }: { message: string | null | undefined }) {
  return message ? <p className="field-error" role="alert">{`The test did not run: ${message}`}</p>
    : null;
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
        : `Last test ${ok ? "passed" : "failed"}${now && at ? ` at ${istStamp(at, now)}` : ""}.`}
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
  const [errors, setErrors] = useState<Partial<Record<IntegrationTarget, string | null>>>({});
  const failed = (target: IntegrationTarget, message: string | null) =>
    setErrors((x) => ({ ...x, [target]: message }));
  const [confirmSend, setConfirmSend] = useState(false);
  const [sending, setSending] = useState(false);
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
    setSending(true);
    setSendState("Sending…");
    try {
      await notificationAction({ action: "test" });
      setSendState("TEST notification recorded; deliveries below update as channels confirm.");
      setRefresh((x) => x + 1);
    } catch {
      setSendState("Could not send the TEST notification. Run `uv run nexus notify check` in a terminal to see why.");
    } finally {
      setSending(false);
      setConfirmSend(false);
    }
  }

  return (
    <div className="grid">
      <Panel id="integration-ai" title="AI providers" className="span-2" index={0}
        actions={<TestButton target="ai" label="Test providers" onDone={done} onError={failed} />}>
        <div className="scroll mid">
        <TestError message={errors.ai} />
        {!d ? pending : ai.status === "loading" && !results.ai ? <Skeleton rows={5} /> : <>
        {ai.status === "error" && !results.ai ? <p className="field-error" role="alert">
          {`Provider status did not load: ${ai.error}`}</p> : null}
        <TestedLine test={lastTest(d.history, "ai")} result={results.ai ?? null} now={now} />
        <table className="table stack">
            <thead><tr><th>Provider</th><th>State</th><th>Quota group</th>
              <th className="right">Models</th><th>Note</th></tr></thead>
            <tbody>
              {providers.map((p, i) => (
                <tr key={`${p.provider}-${p.quota_group ?? i}`}>
                  <td>{p.provider}</td>
                  <td data-label="State"><StatusPill value={!p.configured ? "not_configured" : p.healthy ? "healthy"
                    : "unreachable"} /></td>
                  <td data-label="Quota group">{p.quota_group ?? "—"}</td>
                  <td className="right num" data-label="Models">{p.models ?? "—"}</td>
                  <td className="muted" data-label="Note">{p.cooldown_s ? `cooling down ${Math.round(p.cooldown_s)}s`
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
        actions={<TestButton target="github" label="Test connection" onDone={done} onError={failed} />}>
        <div className="scroll mid">
        <TestError message={errors.github} />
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
              .started_at ? istStamp(d.github.last_discovery.started_at, now) : ""}` : "never"}</dd>
          <dt>Access</dt><dd>{d.github.write_access}</dd>
        </dl>
        <Configure command={d.github.configure} />
        </>}
        </div>
      </Panel>

      <Panel id="integration-notifications" title="Notifications" className="span-2" index={2}
        actions={confirmSend ? (
          <span className="test-action">
            <button type="button" className="btn" onClick={sendTest} disabled={sending}>Send now</button>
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
        <table className="table stack">
          <thead><tr><th>Channel</th><th>Configured</th><th>Last delivery</th>
            <th>Receipt</th><th>Owner confirmed arrival</th></tr></thead>
          <tbody>
            {(["desktop", "email", "telegram"] as const).map((c) => {
              const r = n.last_delivery[c];
              const arrived = n.confirmed_arrival[c];
              return (
                <tr key={c} data-channel={c}>
                  <td>{c}</td>
                  <td data-label="Configured"><StatusPill value={n.channels[c] ? "configured" : "not_configured"} /></td>
                  <td data-label="Last delivery">{r ? <StatusPill value={r.status} /> : "—"}</td>
                  <td className="muted" data-label="Receipt">{r ? `${r.title} · ${r.attempts} attempt${r.attempts === 1
                    ? "" : "s"}${r.delivered_at && now ? ` · ${istStamp(r.delivered_at, now)}`
                    : ""}${r.error ? ` · ${r.error}` : ""}` : "no delivery yet"}</td>
                  <td data-label="Arrival confirmed">{arrived && now ? istStamp(arrived, now) : "—"}</td>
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
        actions={<TestButton target="platform" label="Run live checks" onDone={done} onError={failed} />}>
        <div className="scroll mid" tabIndex={0} role="region" aria-label="Platform services">
        <TestError message={errors.platform} />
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
        <div className="scroll" tabIndex={0} role="region" aria-label="Test history">
        {!d ? pending : d.history.length === 0 ? <Empty>No integration tests recorded yet.</Empty> : (
          <ul className="rows">
            {d.history.map((h) => (
              <li key={h.id} className="row">
                <StatusPill value={h.action === "notify.test_arrival"
                  ? (h.details?.arrived ? "arrived" : "failed")
                  : h.details?.ok ? "ok" : "failed"} />
                <span className="row-main">{`${h.target ?? ""} · ${h.action}`}</span>
                <span className="row-sub num">audit #{h.id}</span>
                <span className="ts">{now && h.at ? istStamp(h.at, now) : ""}</span>
              </li>
            ))}
          </ul>
        )}
        </div>
      </Panel>
    </div>
  );
}
