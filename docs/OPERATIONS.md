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
   - **Dashboard control:** `NEXUS_API_TOKEN` (a long random value) protects stop/resume. The
     API refuses those calls without it, and the dashboard server adds it from `.env`, so the
     browser never sees it. Restart the API after changing it.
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

**Backups:** every `nexus cycle` first copies the database to `data/backups/nexus-<UTC time>.db`.
It uses SQLite's online backup, so the copy is consistent while the API is running, and the copy
is integrity-checked. The newest `NEXUS_BACKUP_KEEP` (default 14) are kept. A failed backup is
reported but doesn't stop the cycle. To restore: stop the API and worker, copy a backup over
`data/database/nexus.db`, then run `uv run nexus audit-verify`.

**Scheduler (optional, persistent):** `scripts/windows/register_daily_task.ps1 -At 02:00`
registers a per-user task that runs the cycle and worker daily, logging to `data/logs`. To remove
it: `Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle'`.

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
| `PolicyViolation: emergency stop` | `data/STOP` exists; run `nexus resume`. |
| Dashboard shows "Offline" | The API is not running or `NEXUS_API_URL` is wrong; the UI keeps the last state and retries with backoff. |
| Visual tests differ on another OS | The baselines are Windows; regenerate them with `--update-snapshots` on the new platform. |
