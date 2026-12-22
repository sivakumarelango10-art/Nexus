# Approvals and security

What NEXUS may do on its own, how you authorise the rest, how to stop it, and how to check what it
did. The full policy model is in [AUTONOMY](AUTONOMY.md), the threat model in
[SECURITY_MODEL](SECURITY_MODEL.md), and the latest audit in [SECURITY_AUDIT](SECURITY_AUDIT.md).

## 1. The defaults

| | Real repositories | The fixture (`nexus-sandbox-fixture`) |
|---|---|---|
| Mode | 2 *analyze* (`NEXUS_AUTONOMY_DEFAULT_MODE`) | 5 *full* |
| Scan, AI analysis | yes | yes |
| Prepare and verify a patch | no (dry-run proposals only, on request) | yes |
| Open a pull request | **no**: only inside `NEXUS_WRITE_ALLOWLIST` and the repository's mode | yes |
| Merge | **never without a person** (hard rule) | through the merge gate: low risk, verified, checks green |
| Create a repository | always asks | — |

The global limit (`NEXUS_AUTONOMY_MODE`, 5) caps every repository. Hard rules can't be loosened by
any setting:
- **Emergency stop:** while it is on, no side effects run.
- **Write scope:** only the fixture and `NEXUS_WRITE_ALLOWLIST` are ever written to.
- **Merges into real repositories** always need a person.
- **Risk tiers:** `critical` is never published, and `high` always needs a person.
- **Archived or inaccessible repositories** are never written to.

## 2. Change what NEXUS may do

Every change needs a reason and is written to the audit log.
```powershell
uv run nexus autonomy show sivakumarelango10-art/Repo
```
```powershell
uv run nexus autonomy set sivakumarelango10-art/Repo --mode 3 --reason "assist on this one"
```
```powershell
uv run nexus autonomy set-global --mode 4 --reason "no unattended merges this week"
```
Other options: `--op merge=approval` (per-operation override), `--categories`, `--max-risk`,
`--max-files`, `--max-lines`, `--max-prs-per-day`, and `reset` to drop a repository's policy.
On the dashboard, use **Autonomy & approvals**.

## 3. Authorise an operation (approvals)

When an operation needs a person, NEXUS creates an **approval**, raises an `approval_required`
alert and waits. Nothing happens until you decide.
```powershell
uv run nexus approvals
```
```powershell
uv run nexus approvals show 3
```
```powershell
uv run nexus approvals approve 3 --reason "reviewed the diff"
```
```powershell
uv run nexus approvals reject 3 --reason "not now"
```
On the dashboard, use **Autonomy & approvals** → *Waiting for you*.

- An approval covers exactly the action it describes: its subject (the repair, the idea) and a
  *pin*, such as the verified commit for a merge. A different subject needs a new approval.
- Approvals expire. An expired one is never acted on; NEXUS asks again. A rejected or expired
  patch goes back to being a local proposal, and its finding reopens.
- Example: approval #3 (create `mindvault-cli`) was waiting for the owner on 2026-12-07.

## 4. Stop NEXUS

| Need | Command | Effect |
|---|---|---|
| Pause everything | `uv run nexus stop` (dashboard: **Emergency stop**) | Creates `data\STOP`; no new side effect starts. Running scans stop between steps. |
| Pause and clear the queue | `uv run nexus stop --cancel` | Also cancels queued jobs |
| Resume | `uv run nexus resume --reason "…" --confirm` | Requires explicit confirmation and a 1–500 char reason (redacted & audited); verifies `data\STOP` is cleared |
| Kill switch | `uv run nexus autonomy kill --reason "…"` | Emergency stop **and** global mode 1 (observe), cancels queued jobs, asks running ones to stop. The previous mode is remembered. Audited. |

## 5. Inspect the audit history

Every side effect, policy change, approval, backup and scan is recorded in an append-only,
hash-chained audit log. Each entry's hash covers the previous one, so editing or deleting an
entry breaks the chain. Details are redacted before they are hashed.

```powershell
uv run nexus audit-verify
```
This checks the whole chain and names the first bad entry, if any.

```powershell
uv run nexus audit-log --limit 50
```
```powershell
uv run nexus audit-log --action approval.
```
```powershell
uv run nexus audit-log --target Repo --json
```
`audit-log` filters by action prefix (`approval.`, `autonomy.`, `db.`, `scan.`, `repair.`),
target substring and actor. On the dashboard, **Security & audit** shows the chain status and
**Autonomy & approvals** shows the policy and approval history.

## 6. API authentication

- **Protected:** all 19 state-changing endpoints (every `POST` in [API_REFERENCE](API_REFERENCE.md)).
  They need the header `X-Nexus-Token: <NEXUS_API_TOKEN>`.
  - A missing or wrong token gets **401**. Tokens are compared in constant time.
  - If `NEXUS_API_TOKEN` is empty, these endpoints are **disabled (503)** rather than open.
- **Not protected:** `GET` endpoints, which are read-only. The API listens on `127.0.0.1` only, and
  CORS allows only the dashboard origin.
- **Where the token lives:** the dashboard server reads `NEXUS_API_TOKEN` at request time and adds
  it only to its own server-side calls. It is never in the browser bundle, the HTML or any API
  response.
- **Optional dashboard-proxy attribution:** set a separate secret in `NEXUS_DASHBOARD_PROXY_TOKEN`
  for both the FastAPI backend and the Next.js server so `POST /api/control/resume` can
  cryptographically verify dashboard-proxy calls (`actor="dashboard_proxy"`,
  `source_verified=true`). Never reuse `NEXUS_API_TOKEN` or expose it to browser JavaScript.
  When unset, resume calls are honestly logged as `direct_api_or_local_proxy`
  (`source_verified=false`).
- **Website protection:** the dashboard refuses control requests from other sites (`Origin` /
  `Sec-Fetch-Site`, 403). It also refuses any `Host` other than `localhost`, `127.0.0.1`, `[::1]`
  or `NEXUS_DASHBOARD_HOSTS` (403), which blocks DNS rebinding.
- **Rotate the token:**
  1. Generate a new value and put it in `.env`:
     ```powershell
     uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
     ```
  2. Restart the API. The dashboard picks up the new value on its next request.

  The token grants no GitHub access; it only controls NEXUS.

## 7. Secrets

- API keys, the SMTP password and the Telegram bot token go in Windows Credential Manager
  (`uv run nexus keys set NAME`). Only the variable *names* are in `.env.example`.
- All logs, audit entries, notifications and memory pass through `nexus.redaction`. The memory
  store refuses text that contains a secret.
- Cloud AI never sees private repository code unless that repository is in
  `NEXUS_CLOUD_AI_ALLOWED_REPOS`.
- Repository content is untrusted input. Text in a repository (README, comments, issues) never
  changes policy or instructions.
