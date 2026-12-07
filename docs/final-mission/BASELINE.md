# Final mission — baseline (2026-12-07 22:07 IST)

Observed by commands at the start of the "ultimate final mission". Nothing here is taken
from earlier reports; each line names the command that produced it.

| Area | Observation | Source |
|---|---|---|
| Git | `main` = `origin/main` = `15b33fb`, working tree clean | `git status -sb` after `git fetch` |
| CI | `15b33fb`, `13bacca`, `9b88ede`: completed / success | `gh run list --limit 3` |
| Doctor | overall WARN: scheduler (Windows task last result 1) and fleet (1 partial) | `nexus doctor` |
| Database | SQLite quick_check ok | `nexus doctor` |
| Audit | hash chain OK, 571 entries | `nexus audit-verify` |
| Backups | latest `nexus-20261207-130228.db`, 10 kept | `nexus doctor` |
| Queue | 0 queued, 0 running; latest job #125 (approval#3) succeeded | `nexus doctor`, `nexus jobs` |
| Docker | engine reachable; dependency cache 6 hits / 3 misses | `nexus doctor` |
| AI | Ollama up (3 models); cloud slots gemini 10, groq 5; quota scope = provider | `nexus doctor` |
| Fleet | 43 repositories: 40 fresh, 1 partial (dependency cannot build in the slim image), 2 empty | `nexus doctor` |
| Agents | 8 goals succeeded, 0 approvals waiting | `nexus doctor` |
| Safety | global mode 5; 0 repositories in the write scope | `nexus doctor` |
| Disk | 62 GB free | `nexus doctor` |
| Daily-cycle task | Ready; last run 2026-12-07 08:34 result 1; **next run 2026-12-08 02:00**; AC-only true, stop on battery true, wake true, IgnoreNew, PT6H | `Get-ScheduledTask` / `Get-ScheduledTaskInfo` |
| Health-check task | Ready; last run 2026-12-07 16:56 result 0; PT10M | same |
| Power | on AC (BatteryStatus 2), 99 % | `Win32_Battery` |
| cycle_runs | 1 row: scheduled, slot 2026-12-07, started 08:34 IST (late start, not on time), succeeded, 39 jobs succeeded | `cycle_runs` (read-only) |
| Scheduler markers | last pair: health-check start 16:56:33, end 16:57:35, exit 0 | `data/logs/scheduler.log` |
| Notifications | deliveries: desktop 41 sent, email 1 sent, telegram 1 sent; arrivals confirmed by the owner (audit #569 telegram, #570 email) | `notification_deliveries`, `audit_logs` |
| API | `GET /api/health` → 200 on :8765 | `Invoke-WebRequest` |
| Dashboard | `GET /` → 200 on :3000 | `Invoke-WebRequest` |
| Restart collector | present, **not armed** (`data/evidence/restart-armed.json` absent); Startup folder holds only the NEXUS launcher and Ollama | file check |

## Acceptance at baseline

47 of 49 criteria verified. Pending:

- **23**: a real scheduled cycle that starts on time at 02:00. The only `cycle_runs` row started
  at 08:34, so it does not qualify.
- **24**: a real Windows restart with recovery verified after sign-in.

## Security item open at baseline

The Gmail app password was exposed during the notification set-up. It works (the test arrived),
but the owner must revoke it and store a new one. See `SECURITY_REPORT.md`.
