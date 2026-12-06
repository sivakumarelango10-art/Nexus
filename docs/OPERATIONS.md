# NEXUS AI — operations guide

## 1. Prerequisites
Windows 11, Python 3.13 with `uv`, Node 22+, Docker Desktop (scanning sandbox), the GitHub CLI
signed in (`gh auth login`), and optionally Ollama with `qwen3:4b` for local AI.

## 2. Configuration
1. Copy `.env.example` to `.env` (already present) and fill in what you use:
   - **AI keys:** Gemini/Groq keys are optional. Store them in Windows Credential
     Manager with `uv run nexus keys set GEMINI_API_KEY_01`, or put them in `.env`; never commit them.
   - **Where cloud AI may be used:** `NEXUS_CLOUD_AI_ALLOWED_REPOS` lists the repositories whose
     code may go to cloud models; everything else stays on Ollama.
   - **Where NEXUS may write:** only the fixture plus `NEXUS_WRITE_ALLOWLIST` (comma-separated
     `owner/repo`). Leave the allowlist empty to keep your existing repos read-only.
   - **Budgets:** `NEXUS_MAX_PRS_PER_DAY`, `NEXUS_MAX_NEW_REPOS_PER_WEEK`,
     `NEXUS_DAILY_SCAN_LIMIT`, `NEXUS_AUTO_MERGE`, `NEXUS_AUTO_CREATE_PROJECTS`,
     `NEXUS_MIN_IDEA_SCORE`.
   - **Control token:** `NEXUS_API_TOKEN` must be set. Section 4 explains how it is used.
2. Check the setup with `uv run nexus status`.

## 3. Daily operation
| Task | Command |
|---|---|
| Plan and run today's cycle | `uv run nexus cycle` (plans, then runs the worker until idle) |
| Inspect queue | `uv run nexus jobs` |
| Emergency stop (also cancels queued) | `uv run nexus stop --cancel` |
| Resume | `uv run nexus resume` |
| Repair one finding (no writes) | `uv run nexus repair --finding N --dry-run` |
| Merge PRs whose checks finished | `uv run nexus merge-pending` |
| Ideas / create a project | `uv run nexus ideas generate`, `uv run nexus create` |
| Prove the full loop on the fixture | `uv run nexus fixture e2e` |
| Verify the audit hash chain | `uv run nexus audit-verify` |
| Back up the database now | `uv run nexus backup [--keep N]` |

## 3a. Scheduled daily cycle
`scripts/windows/register_daily_task.ps1 -At 02:00` registers the per-user task
**"NEXUS AI daily cycle"**, which runs `uv run nexus cycle --scheduled` and appends to
`data/logs/scheduler.log`. Check it with:
```powershell
Get-ScheduledTask 'NEXUS AI daily cycle' | Get-ScheduledTaskInfo
```
When it runs (measured on this machine, 2026-12-06):
- **You must be signed in to Windows.** The task runs only while you are logged on; a locked screen
  is fine. That's deliberate: the GitHub token sits in your Credential Manager, which is only
  unlocked while you're signed in. After a restart, nothing runs until you sign in.
- **The PC must be on and awake at 02:00.** The task doesn't wake the PC (`WakeToRun` is off, and
  this power plan has wake timers disabled). This PC sleeps after 3 hours idle.
- **A missed 02:00 run catches up.** `StartWhenAvailable` is on, so it runs as soon as the PC is
  next awake and you're signed in.
- **Not on battery.** It won't start on battery, and a running cycle stops if the laptop is
  unplugged (Windows defaults).
- **Docker Desktop must be running,** or scans fail. Enable "Start Docker Desktop when you sign in".
- **Limits:** at most 6 hours per run, and one instance at a time.
- **Remove it:** `Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle' -Confirm:$false`

## 3c. Failure notifications
NEXUS raises an alert for events that need you, not for every log line:

| Event | Category | Severity |
|---|---|---|
| Cycle started / completed (all jobs fine) | `cycle_started` / `cycle_completed` | INFO / SUCCESS |
| Cycle completed with failed jobs | `cycle_completed` | WARNING |
| Cycle failed | `cycle_failed` | ERROR |
| Cycle interrupted (process ended mid-run: shutdown, restart, crash, kill) | `cycle_interrupted` | ERROR |
| Cycle still "running" but silent for `NEXUS_CYCLE_STALE_MINUTES` | `cycle_unresponsive` | WARNING |
| A second cycle requested while one runs (it is skipped) | `cycle_skipped` | WARNING |
| Scheduled run never started (PC off/asleep, signed out, on battery) | `cycle_missed` | ERROR |
| GitHub authentication failed (401/403, missing credential) | `github_auth` | ERROR |
| AI provider unavailable or quota exhausted | `ai_provider` | ERROR |
| Repository scan failed | `scan_failed` | WARNING |
| Backup failed (the cycle continues) | `backup_failed` | ERROR |
| Database integrity / audit-chain check failed (the cycle stops) | `db_integrity` | CRITICAL |
| Worker crashed or stalled (jobs with expired leases are re-queued) | `worker_crash` | WARNING |
| A job failed after its last retry | `cycle_failed` | WARNING |
| Critical security finding in a scan | `security_issue` | CRITICAL |
| Repair blocked: human approval required | `approval_required` | WARNING |

Every alert is stored in SQLite (`notifications`, with one `notification_deliveries` row per
channel) and shown in the dashboard. Message text is redacted (tokens, keys, passwords), stripped
of control characters and length-limited before it is stored or sent.

### Channels (all free; none required)
| Channel | Turn on | Minimum severity (default) |
|---|---|---|
| Dashboard notification centre | always on | everything |
| Windows desktop toast | `NEXUS_NOTIFY_DESKTOP=true` | `NEXUS_NOTIFY_DESKTOP_MIN=WARNING` |
| Email (any SMTP server, e.g. Gmail app password) | `NEXUS_NOTIFY_EMAIL_TO`, `NEXUS_NOTIFY_EMAIL_FROM`, `NEXUS_SMTP_HOST`, `NEXUS_SMTP_PORT` (587 STARTTLS / 465 TLS), `NEXUS_SMTP_USER` | `NEXUS_NOTIFY_EMAIL_MIN=ERROR` |
| Telegram bot | `NEXUS_TELEGRAM_CHAT_ID` | `NEXUS_NOTIFY_TELEGRAM_MIN=ERROR` |

Secrets never go in `.env` or chat. Store them in Windows Credential Manager (you type them at a
hidden prompt) or as process environment variables:
```powershell
uv run nexus keys set NEXUS_SMTP_PASSWORD
```
```powershell
uv run nexus keys set NEXUS_TELEGRAM_BOT_TOKEN
```
`uv run nexus keys list` shows only whether each is set. Desktop toasts use the built-in Windows
PowerShell 5.1; nothing is installed. Windows "Do not disturb" / Focus hides the banner, but the
toast still lands in the notification centre (Win+N).

Other settings: `NEXUS_NOTIFY_MUTE=scan_failed,cycle_started` (categories kept in the dashboard
but not sent anywhere), `NEXUS_NOTIFY_DEDUPE_MINUTES=360` (a repeat of the same unacknowledged
alert inside this window only increases its `×N` counter; an escalation to a higher severity is
sent again), `NEXUS_NOTIFY_RETENTION_DAYS=90` (acknowledged alerts older than this are deleted;
unacknowledged ones are kept).

### Delivery, retries and failures
A failed send is retried after 1, 2, 4, 8 minutes (5 attempts in all); errors that cannot succeed
(bad credentials, unknown chat, channel switched off) fail at once. Pending retries are sent by the
API's health loop (every 5 minutes) and at the end of each cycle, or by hand with
`uv run nexus notify deliver`. The dashboard shows each channel's status per alert
(`desktop sent`, `email failed ×5`; hover for the error). Alert recording and delivery never raise:
a broken channel can't stop the worker, the scheduler or a cycle.

### Acknowledging
Dashboard → **Notifications** → *Acknowledge* (or *Acknowledge all*). The nav badge counts unread
alerts and takes the colour of the most severe one. From the CLI:
```powershell
uv run nexus notify list
```
```powershell
uv run nexus notify ack --id 12
```
```powershell
uv run nexus notify ack --all
```
Acknowledging cancels sends still pending for that alert. An acknowledged security finding or
missed run stays quiet; a *new* event of the same kind alerts again.

### Missed and interrupted runs
Every cycle writes a `cycle_runs` row (`running` → `succeeded` / `failed` / `interrupted` /
`skipped`) with its process id and a 30-second heartbeat, and holds a database lock so two cycles
never run together. `uv run nexus health-check` (also run by the API at start and every 5 minutes,
and at the start of every cycle) then:
- marks a `running` row whose process no longer exists as **interrupted** (never as succeeded),
  releases its lock and alerts;
- warns when the process exists but the heartbeat is older than `NEXUS_CYCLE_STALE_MINUTES`;
- reports each scheduled slot (`NEXUS_CYCLE_TIME`, local time) with no cycle started within
  `NEXUS_CYCLE_GRACE_HOURS` as **missed**, once per day. Only slots after monitoring began are
  judged, and at most the last 7 days;
- reports jobs whose worker lease expired.

Sleep is detected too: a gap between heartbeats is recorded in the run's summary.
After a Windows restart: register the sign-in check so it runs as soon as you log on:
```powershell
scripts\windows\register_daily_task.ps1 -At 02:00 -HealthCheckAtLogon
```
Without it, the check still runs with the next cycle (the catch-up run that `StartWhenAvailable`
starts after sign-in) or whenever the API starts. To recover from a missed or interrupted run,
run a cycle by hand; it re-queues anything left over:
```powershell
uv run nexus cycle
```

### Test delivery
```powershell
uv run nexus notify test --severity WARNING
```
This prints the stored alert with each channel's delivery status. The dashboard has a *Send test
alert* button (WARNING). An INFO test stays dashboard-only when the desktop minimum is WARNING, as
designed.

## 3b. Backups
- **Automatic:** every `nexus cycle` first runs a backup. A failed backup is logged
  (`backup failed: ...` in `scheduler.log`) but never stops the cycle.
- **Manual:** `uv run nexus backup` (or `--keep N` for a different number kept).
- **How it works:**
  - SQLite's online backup API takes a consistent snapshot even while the API and worker are
    writing. Tested at about 200 writes per second.
  - Each copy must pass `PRAGMA integrity_check` before it is kept.
  - A copy that fails partway is deleted, never left looking like a backup.
- **Where:** `data/backups/nexus-YYYYMMDD-HHMMSS.db` (UTC). That folder is git-ignored. It's on
  the same disk as the database, so also copy it somewhere off this disk now and then.
- **Retention:** the newest `NEXUS_BACKUP_KEEP` (default 14) are kept. Only files named exactly
  `nexus-YYYYMMDD-HHMMSS.db` are ever deleted; anything else in the folder is left alone.
- **Secrets:** backups contain no API keys or tokens; those live in `.env` and Credential
  Manager. They do contain your repository names and scan findings, so keep them private.

### Check a backup without touching live data
```powershell
$tmp = Join-Path $env:TEMP "nexus-restore-check"
New-Item -ItemType Directory -Force "$tmp\database" | Out-Null
Copy-Item F:\Nexus\data\backups\nexus-YYYYMMDD-HHMMSS.db "$tmp\database\nexus.db"
$env:NEXUS_DATA_DIR = $tmp; uv run nexus audit-verify; uv run nexus jobs --limit 5
Remove-Item Env:NEXUS_DATA_DIR; Remove-Item -Recurse -Force $tmp
```

### Restore the live database
1. Stop everything that writes. From `F:\Nexus`, run:
   ```powershell
   uv run nexus stop --cancel
   Get-ScheduledTask 'NEXUS AI daily cycle' | Stop-ScheduledTask
   Get-NetTCPConnection -LocalPort 8765 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess }
   ```
   Also close any window running `uv run nexus worker`.
2. Move the current database aside. Move its `-wal` and `-shm` files **with it**: a leftover WAL
   file would be replayed into the restored database and corrupt it.
   ```powershell
   $stamp = Get-Date -Format yyyyMMdd-HHmmss
   New-Item -ItemType Directory -Force "data\database\pre-restore-$stamp" | Out-Null
   Move-Item data\database\nexus.db* "data\database\pre-restore-$stamp\"
   ```
3. Copy the chosen backup in, then verify it:
   ```powershell
   Copy-Item data\backups\nexus-YYYYMMDD-HHMMSS.db data\database\nexus.db
   uv run nexus audit-verify
   ```
4. Resume, then start the services again:
   ```powershell
   uv run nexus resume
   scripts\windows\start_nexus.ps1
   ```
   Jobs that were running after the backup was taken are re-queued automatically when their
   lease expires.

## 4. Dashboard
- `scripts/windows/start_nexus.ps1` starts the API (`nexus serve`, port 8765) and the built
  dashboard (`npm run start`, port 3000).
- The dashboard server reads `NEXUS_API_URL` (default `http://127.0.0.1:8765`) and
  `NEXUS_API_TOKEN` at runtime, so the browser never sees the token.
- Rendering:
  - `?gl=off` forces the 2D fallback; `?gl=force` skips WebGL detection.
  - The quality tier adapts automatically, and reduced motion is honoured.
- **Avatar:** to replace the procedural avatar, put a GLB you are licensed to use at
  `apps/dashboard/public/models/avatar.glb`. Clips named `idle`, `scanning`, `repairing`,
  `merging` or `creating` are crossfaded by agent state. Then run `npm run build`; the file is
  detected at build time.

## 4a. Authentication
- **Protected (need `X-Nexus-Token`):** `POST /api/control/stop`, `POST /api/control/resume`
  and `POST /api/discovery/runs`, which are all the API's state-changing endpoints.
  - No token or a wrong token → **401**. Tokens are compared in constant time.
  - If `NEXUS_API_TOKEN` is empty, these endpoints are **disabled (503)** rather than open.
- **Not protected (read-only):** all `GET` endpoints (`/api/health`, `/api/state`,
  `/api/events`, repositories, scans, findings, jobs, repairs, ideas, policy, AI status, audit
  verify). They are served only on `127.0.0.1`, and CORS allows only the dashboard origin.
- **Where the token lives:**
  - The dashboard server reads it from `NEXUS_API_TOKEN` or the root `.env` on each request and
    adds it only to its own `/control/*` call to the API.
  - It's never in the browser bundle, the HTML or any API response; this was checked against the
    build output.
- **Website protection:** the dashboard refuses `/control/*` requests from other websites
  (`Origin` / `Sec-Fetch-Site`, 403). Both dashboard routes also refuse any `Host` other than
  `localhost`, `127.0.0.1` or `[::1]` (403), which blocks DNS rebinding. To serve the dashboard
  under another hostname, list it in `NEXUS_DASHBOARD_HOSTS`.
- **Rotate the token:**
  1. Put a new value in `.env`:
     `python -c "import secrets; print(secrets.token_urlsafe(32))"`
  2. Restart the API. The dashboard picks the new value up on its next request.
  3. Never paste the token into chat, issues or screenshots.
- **Token lost or leaked:** rotate it as above. It only controls stop, resume and discovery; it
  grants no GitHub access.

## 5. Verification
```
uv run ruff check backend tests; uv run pyright; uv run pytest
cd apps/dashboard; npm run lint; npm run typecheck; npm test; npm run build
npx playwright test --project=chromium --project=no-webgl   # UI gates
npx playwright test --project=perf                           # needs a GPU
```

## 6. Troubleshooting
| Symptom | Cause / fix |
|---|---|
| Scan `partial`, coverage < 1 | A step hit its limit (often a slow dependency install). Raise `NEXUS_SANDBOX_TIMEOUT_S` or accept it; partial scans never close findings. |
| Repair job `blocked` | Risk tier high or critical, or the repo is outside write scope. Review it yourself. |
| PR stays `pr_opened` | Checks are pending or failing; `merge-pending` re-evaluates. Failing checks are never overridden. |
| No desktop toast | `NEXUS_NOTIFY_DESKTOP=true`? Severity below `NEXUS_NOTIFY_DESKTOP_MIN`? Focus/Do not disturb hides banners (check Win+N). Settings → System → Notifications → "Windows PowerShell" must be allowed. The alert's delivery row shows the error. |
| Email `failed` at once | Wrong password or server rejected login (permanent). Re-store it with `nexus keys set NEXUS_SMTP_PASSWORD`; Gmail needs an app password. |
| Telegram `failed` at once | Bad bot token, or the chat id is wrong / you never sent the bot a message. |
| Missed-run alert after the PC was off | Expected. Acknowledge it and run `uv run nexus cycle` to catch up. |
| Cycle shows `interrupted` | The process ended mid-run (restart, shutdown, kill). Jobs are re-queued; run `nexus cycle`. |
| `PolicyViolation: emergency stop` | `data/STOP` exists; run `nexus resume`. |
| Stop/Resume button fails with 503 | `NEXUS_API_TOKEN` is empty; set it and restart the API. |
| Stop/Resume fails with 401 | The API was started with a different token. Restart the API after editing `.env`. |
| Dashboard returns 403 | It was opened through a hostname that isn't allowed; use `localhost` or set `NEXUS_DASHBOARD_HOSTS`. |
| Scheduled cycle didn't run | Check `Get-ScheduledTaskInfo`: the PC was asleep, on battery or signed out (section 3a). It catches up at the next sign-in or wake. |
| Database damaged | Restore from `data/backups` (section 3b). |
| Dashboard shows "Offline" | The API is not running or `NEXUS_API_URL` is wrong; the UI keeps the last state and retries with backoff. |
| Visual tests differ on another OS | The baselines are Windows; regenerate them with `--update-snapshots` on the new platform. |
