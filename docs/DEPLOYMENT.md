# Deployment

NEXUS is deployed as a **single local installation** on the owner's Windows PC. The PC holds all
state and does all work. One small, secret-free GitHub Actions workflow runs in the cloud. First
install: [INSTALLATION](INSTALLATION.md).

## 1. What runs where

| Local (`F:\Nexus`, this PC) | GitHub Actions (cloud, free) |
|---|---|
| API (`nexus serve`, 127.0.0.1:8765) | CI for NEXUS itself (`ci.yml`: ruff, pyright, pytest, ESLint, tsc, vitest, production build) |
| Dashboard (`next start`, localhost:3000) | `public-snapshot.yml`: started by hand: an anonymous inventory of **public** repository metadata, uploaded as an artifact (no secrets, private repositories invisible) |
| Daily cycle and health check (Task Scheduler) | |
| Docker sandbox, dependency cache | |
| Ollama (local AI, embeddings) | |
| SQLite database, backups, audit log, logs | |

The local installation is the only writer of state. Nothing in the cloud assumes it is online,
and nothing in the cloud holds a token for the owner's private repositories.

## 2. Local services

| Service | How it starts | Health |
|---|---|---|
| API | `scripts\windows\start_nexus.ps1` (or the sign-in shortcut) | `GET /api/health` → `status=ok`, `database=ok` |
| Dashboard | same script; serves the production build in `apps/dashboard/.next` | HTTP 200 on `/` |
| Daily cycle | Task Scheduler, 12:10 AM IST, mains power only ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)) | `nexus doctor` → scheduler |
| Health check | Task Scheduler, at sign-in | same |

`start_nexus.ps1`:
- holds a per-user mutex, so two starts don't race;
- starts only the services that aren't already healthy;
- logs to `data\logs\api.log`, `dashboard.log` and `startup.log`;
- exits non-zero if a health check fails. `-CheckOnly` only reports; `-NoBrowser` is for
  sign-in starts.

Start at sign-in (a Startup-folder shortcut, which avoids Task Scheduler's job-object teardown):
```powershell
scripts\windows\register_startup_task.ps1
```
Remove it with `-Unregister`.

The Playwright suite builds into `apps/dashboard/.next-e2e` and runs on its own ports (API 8799,
web 3100), so it can run while the real dashboard serves `.next`. `NEXUS_E2E_API_PORT` and
`NEXUS_E2E_WEB_PORT` change the ports, for example to run two test files side by side.

## 3. Network exposure

Default: **loopback only**. The API binds `127.0.0.1`, CORS allows only the local dashboard, and the
dashboard refuses other `Host` headers (DNS-rebinding guard). Do not set `NEXUS_API_HOST=0.0.0.0`.

The dashboard also binds `127.0.0.1` only (`npm run start`, since 2026-12-12). Before that it
listened on every network, and anyone on the same Wi-Fi could send it a request with a forged
`Host: localhost` header that the action guard accepted as local.

**Self-healing (2026-12-12):** the health check (sign-in, on wake) and the daily cycle probe the
API and the dashboard and, if either is down, start `scripts/windows/start_nexus.ps1 -NoBrowser` in its own
process (outside the task, like a catch-up cycle), at most every 10 minutes. The script starts
only what is missing. Audit entry: `services.restart_requested`.

### Remote access from your own devices: Tailscale Serve (set up 2026-12-12)

Free, no card, and only devices signed into the owner's Tailscale account can connect:
1. Serve the local dashboard on the tailnet over HTTPS (Tailscale's own certificate; the setting
   persists across restarts):
   ```powershell
   & "C:\Program Files\Tailscale\tailscale.exe" serve --bg http://127.0.0.1:3000
   ```
2. Allow that name for dashboard actions in the root `.env` (the dashboard reads it there too):
   `NEXUS_DASHBOARD_HOSTS=<pc>.<tailnet>.ts.net`, then restart the dashboard.
3. On a phone or another computer: install Tailscale, sign in with the same account, and open
   `https://<pc>.<tailnet>.ts.net`. The PC must be on.

Check with `tailscale serve status`; turn it off with `tailscale serve --https=443 off`. The API
stays on loopback and is never served.

Cloudflare Tunnel with Cloudflare Access also works, but Access needs either a domain on Cloudflare
or a Zero Trust account, whose free plan still asks for payment details. A quick
`*.trycloudflare.com` link has no sign-in and must not be used with this dashboard. Like Tailscale,
every tunnel stops working when the PC is off.

### Public read-only status page: Cloudflare (set up 2026-12-12)

The only part of NEXUS that stays reachable with the PC off: a static page
(`apps/status-site`) plus one `snapshot.json`, on Cloudflare's free plan (no card). Cloudflare
now creates new Pages projects as Workers with static assets, so the address is
`https://<project>.<account>.workers.dev` and publishing uses `wrangler deploy --assets`.
It shows the data as of the last publish, says how old it is, and has no buttons.
- **What it shows** (`NEXUS_SNAPSHOT_DETAIL=summary`, the default): status, the nightly cycle
  (next run, recent runs, catch-up), daily contribution state, fleet counts and average health, public
  repositories with health and last scan, open finding counts by severity, job counts, alert
  counts and platform check states. Private repositories appear only as a count; no alert title,
  job error, finding text, path, setting or token is published (`backend/nexus/ops/snapshot.py`
  copies allowlisted fields only). `NEXUS_SNAPSHOT_DETAIL=full` adds private repository names,
  job targets, alert titles and check summaries; the page is public either way.
- **When:** `nexus health-check` (sign-in, on wake) publishes at most every
  `NEXUS_SNAPSHOT_EVERY_MINUTES` (60, with 5 minutes of slack). `uv run nexus snapshot publish`
  publishes now; `uv run nexus snapshot export` only writes `data/status-site`.
- **Setup, once** (done on 2026-12-12):
  1. `cd apps/status-site; npm ci`
  2. `npx wrangler login --scopes account:read user:read pages:write workers_scripts:write`
     and approve in the browser on this PC (free Cloudflare account; only these permissions).
  3. `npx wrangler pages project create <name> --production-branch main`
  4. In `.env`: `NEXUS_SNAPSHOT_PUBLISH=true`, `NEXUS_SNAPSHOT_PROJECT=<name>`, then
     `uv run nexus snapshot publish`, which prints the address.
- **Headers:** `_headers` sets a strict CSP, `noindex`, `no-referrer`, and `no-cache` for
  `snapshot.json`; the file itself is not served.
- **Off:** `NEXUS_SNAPSHOT_PUBLISH=false` stops publishing; delete the Worker in the Cloudflare
  dashboard to take the page down. Live control stays on the PC and Tailscale.

## 4. Upgrading

The page **Updates & self-repair** does all of this with a test run first and an automatic way back
([SELF_CARE](SELF_CARE.md)). By hand:

1. Check the release notes ([RELEASE_NOTES](RELEASE_NOTES.md)).
2. Stop NEXUS and take a backup:
   ```powershell
   uv run nexus stop
   ```
   ```powershell
   uv run nexus backup
   ```
3. Close the API and dashboard windows and wait for any running worker to exit. `uv sync`
   replaces `.venv\Scripts\nexus.exe`, which fails ("os error 32") while any NEXUS process
   still has it open. Then update and rebuild:
   ```powershell
   git pull --ff-only; uv sync
   ```
   ```powershell
   cd apps\dashboard; npm ci; npm run build; cd ..\..
   ```
   The scheduled tasks run with `uv run --no-sync`, so they never install anything themselves
   and use whatever `uv sync` last installed.
4. Start the API and dashboard again (`scripts\windows\start_nexus.ps1`), and resume:
   ```powershell
   uv run nexus resume --reason "deployment verified" --confirm
   ```
   ```powershell
   uv run nexus doctor
   ```

**Schema changes:** opening the database adds new nullable columns and new tables automatically.
This is additive only: nothing is dropped, renamed or rewritten. A change that needs more refuses
to run ("write an explicit migration") until one is written. Take a backup before any such
migration; `data\backups\pre-migration\` holds the copy made by hand before the autonomy schema
change on 2026-12-06.

If the scheduled task's command changed in a release, run `scripts\windows\update_task_action.ps1`.
It changes only the command and keeps the triggers and power settings.

## 5. Verifying a deployment

```powershell
uv run nexus doctor
```
```powershell
uv run nexus backup --verify-restore
```
```powershell
uv run nexus fixture e2e
```
The last command exercises the whole pipeline on the private fixture repository. Release-level
verification (all test suites and gates) is in [TESTING_AND_QA](TESTING_AND_QA.md).

## 6. Resource limits in force

| Resource | Limit | Setting |
|---|---|---|
| Scans per cycle | 5 | `NEXUS_DAILY_SCAN_LIMIT` |
| Agent tasks at once | 3 (heavy roles 1 each) | `NEXUS_AGENT_CONCURRENCY` |
| Local AI requests at once | 1 | `NEXUS_OLLAMA_MAX_PARALLEL` |
| Local model context | 8,192 tokens | `NEXUS_OLLAMA_NUM_CTX` |
| Sandbox step | 2 CPUs, 4 GB, 900 s | `NEXUS_SANDBOX_*` |
| Repository size | 500 MB | `NEXUS_MAX_REPO_SIZE_MB` |
| Dependency cache | 10 GB | `NEXUS_DEP_CACHE_MAX_MB` |
| Backups kept | 14 | `NEXUS_BACKUP_KEEP` |
| Cycle run time | 6 h | Task Scheduler `PT6H` |
| PRs per day / new repositories per week | 3 / 1 | `NEXUS_MAX_PRS_PER_DAY`, `NEXUS_MAX_NEW_REPOS_PER_WEEK` |
| Notifications kept (acknowledged) | 90 days | `NEXUS_NOTIFY_RETENTION_DAYS` |
| Logs | rotated by each cycle | `logging_setup.rotate_logs` |

Hardware at audit time: i7-11850H (8 cores), 31.7 GB RAM, RTX A2000 4 GB, Docker Desktop (WSL2,
16 GB). Disk is the tightest resource.

## 7. GitHub Actions cost

CI runs on every push to `main` and on pull requests. The NEXUS repository is public, and
GitHub-hosted runners are free for public repositories. Because it is public, nothing in it may
contain a secret or private data: `.env`, `data\` and `workspace\` are git-ignored, and gitleaks
checks the history. The workflows pin every
action to a commit SHA and use a read-only token ([SECURITY_AUDIT](SECURITY_AUDIT.md)). Check
GitHub's current billing terms before adding workflows.
