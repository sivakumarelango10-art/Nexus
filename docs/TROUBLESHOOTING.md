# Troubleshooting

Start with the health report. It checks every part of the platform without changing anything, and
says what to do next:
```powershell
uv run nexus doctor
```
The same report is on the dashboard (Overview → Platform health) and at `GET /api/diagnostics`.
Logs are in `data\logs`: `scheduler.log` (the task wrapper's start/signal/end lines),
`scheduler-cycle.log` and `scheduler-health-check.log` (each command's output), `api.log`,
`dashboard.log` and `startup.log`.

## Scheduler and cycles

| Symptom | Cause / fix |
|---|---|
| Task *Last Run Result* `2` | Not an error: the cycle finished with work postponed, usually because Docker was down. The jobs stay queued and run next time. |
| Task *Last Run Result* `3` | Skipped: another cycle was running. |
| Task *Last Run Result* `1` | The cycle failed or jobs failed. Look at the end of `scheduler-cycle.log`, then `uv run nexus jobs`. |
| Task *Last Run Result* `5` (health check) | It could not check: the database was not ready (locked, still starting) or a check failed. The output (`scheduler-health-check.log`) says `not_ready` or `check_failed` with the reason. Not a sign of corruption; `uv run nexus doctor` checks integrity. |
| Task *Last Run Result* `124` | The wrapper's time bound was reached and it stopped the command. `scheduler.log` has `"timeout":true`. |
| Task *Last Run Result* `125` | The wrapper could not start the command: its `end` line in `scheduler.log` has the `error` (NEXUS folder or `uv` not found). If the folder itself was missing, look in `%LOCALAPPDATA%\NEXUS\scheduler-wrapper.log`. |
| Task *Last Run Result* `0xC000013A` | Windows sent the task's console a control event (closed, Ctrl+C, sign-out). `scheduler.log` has a `signal` line naming it ([REAL_REBOOT_VERIFICATION](operations/REAL_REBOOT_VERIFICATION.md)). A Task Scheduler stop shows `0x41306` instead. |
| `267011` / `267009` | Windows codes for "has not run yet" and "running". Not errors. |
| Scheduled cycle didn't run | The PC was asleep, signed out or **on battery**. The cycle runs on mains power only, by design. It catches up at the next wake or sign-in while plugged in ([SCHEDULER_OPERATIONS §3](SCHEDULER_OPERATIONS.md#3-when-the-cycle-can-run)). |
| Missed-run alert after the PC was off | Expected. Acknowledge it and run `uv run nexus cycle`. |
| Cycle shows `interrupted` | The process ended mid-run (restart, shutdown, kill). Jobs are re-queued; run `uv run nexus cycle`. |
| `scheduler.log` has spaced-out text (`b a c k u p`) | Lines written before 2026-12-07 are UTF-16, from the old task command. New lines are UTF-8. Run `scripts\windows\update_task_action.ps1` if the task still uses the old command. |
| `uv sync` or `uv run` fails with "os error 32" (file in use) | uv tried to reinstall NEXUS (after `git pull` or a `pyproject.toml` change) while the API or a worker has `.venv\Scripts\nexus.exe` open. Until you upgrade, use `uv run --no-sync …`. To upgrade, close NEXUS first ([DEPLOYMENT §4](DEPLOYMENT.md)). The scheduled tasks always run with `--no-sync`. |
| Jobs show `deferred: Docker …` | Docker was unavailable. Start Docker Desktop, then run `uv run nexus worker`. |

## Scans and sandbox

| Symptom | Cause / fix |
|---|---|
| Every scan fails at once | Docker Desktop isn't running. The cycle starts it when `NEXUS_DOCKER_AUTOSTART=true`; by hand, start Docker Desktop and run `uv run nexus worker`. |
| Scan `partial`, coverage < 1 | A check was skipped or timed out, often a dependency install. The Repositories page shows which category and why. Partial scans are capped and never close findings ([REPOSITORY_SCANNING](REPOSITORY_SCANNING.md)). |
| Finding `dependency-install-network` | The package registry was slow or unreachable from this PC. This is the environment, not a code defect: rescan later. |
| `EINTEGRITY` or hash-mismatch errors during installs | The dependency cache is corrupted. NEXUS wipes it and retries without it automatically; to clear it by hand, run `uv run nexus cache clear`. |
| Cache volumes are large | `uv run nexus cache status`, then `uv run nexus cache prune` (enforces `NEXUS_DEP_CACHE_MAX_MB`). |
| A finding is a false positive | Repositories → select the repo → **Dismiss…** (reason required), or `uv run nexus findings REPO --triage ID --as false_positive --reason "…"`. Reopen with `--as open`. |
| Stop one scan | `uv run nexus jobs --cancel ID`. A queued job is cancelled at once; a running scan stops before its next step. |

## AI providers

| Symptom | Cause / fix |
|---|---|
| Gemini or Groq paused after a 429 | Expected. A rate limit pauses that provider (`Retry-After`, or backoff 60 s → 900 s) and work moves to another provider or to Ollama ([AI_PROVIDER_ROUTING §4](AI_PROVIDER_ROUTING.md)). |
| `nexus ai status` shows `breaker open` | That provider failed 3 times in a row. It is retried automatically after the cooldown. |
| `RoutingFailure … ollama: network error` | Ollama isn't running: start it, or check `OLLAMA_BASE_URL`. Private requests never fall back to cloud models. |
| Local answers are very slow | Only one local request runs at a time (`NEXUS_OLLAMA_MAX_PARALLEL=1`) and the 4 GB GPU spills to the CPU while the 3D dashboard is open. Close the dashboard tab, or use `--public` for non-private work. |
| Memory search ignores meaning | Embeddings are off or Ollama is down. Run `uv run nexus memory reindex` when Ollama is up. |

## Repairs and GitHub

| Symptom | Cause / fix |
|---|---|
| Repair job `blocked` | Risk tier high or critical, or the repository is outside the write scope. Review it yourself ([APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md)). |
| PR stays `pr_opened` | Checks are pending or failing; `merge-pending` re-evaluates them. Failing checks are never overridden. |
| `github_auth` alert | `gh auth status`. Sign in again with `gh auth login`. |
| `PolicyViolation: emergency stop` | `data\STOP` exists; run `uv run nexus resume --reason "…" --confirm`. |

## Notifications

| Symptom | Cause / fix |
|---|---|
| No desktop toast | Check that `NEXUS_NOTIFY_DESKTOP=true` and that the severity is not below `NEXUS_NOTIFY_DESKTOP_MIN`. Focus / Do not disturb hides banners (check Win+N). Settings → System → Notifications → "Windows PowerShell" must be allowed. The alert's delivery row shows the error. |
| Email `failed` at once | Wrong password, or the server rejected the login (permanent). Store it again with `nexus keys set NEXUS_SMTP_PASSWORD`; Gmail needs an app password. |
| Telegram `failed` at once | Bad bot token, a wrong chat id, or you never sent the bot a message. |

## API and dashboard

| Symptom | Cause / fix |
|---|---|
| Dashboard shows "Offline" | The API isn't running, or `NEXUS_API_URL` is wrong. The UI keeps the last state and retries with backoff. Check with `scripts\windows\start_nexus.ps1 -CheckOnly`. |
| Control buttons fail with 503 | `NEXUS_API_TOKEN` is empty. Set it and restart the API. |
| Control buttons fail with 401 | The API was started with a different token. Restart the API after editing `.env`. |
| Dashboard returns 403 | It was opened through a host name that isn't allowed. Use `localhost`, or set `NEXUS_DASHBOARD_HOSTS`. |
| 3D scene missing | WebGL is unavailable or the context was lost; the 2D fallback is shown. `?gl=force` forces 3D, `?gl=off` forces 2D ([3D_COMMAND_CENTRE](3D_COMMAND_CENTRE.md)). |
| `npm run e2e` fails at the visual gate | The baselines are Windows screenshots. If the UI changed on purpose, review and regenerate them with `npx playwright test -g "gate 3" --update-snapshots=all`. |

## Database

| Symptom | Cause / fix |
|---|---|
| `db_integrity` alert, cycle stopped | Restore from a backup ([BACKUP_AND_RECOVERY §4](BACKUP_AND_RECOVERY.md#4-restoring-the-live-database)). |
| `database is locked` | Two writers waited too long, usually a manual worker during a cycle. Retry; jobs are leased, so nothing runs twice. |
| Audit chain broken | `uv run nexus audit-verify` names the first bad entry. Restore the newest backup whose chain verifies. |
