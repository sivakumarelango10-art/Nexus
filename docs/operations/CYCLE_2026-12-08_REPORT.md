# Scheduled cycle, slot 2026-12-08 02:00 IST

Acceptance criterion 23 ("An on-time 02:00 run") is verified only by the Windows task starting
the cycle on its own, at its slot, under its real settings. This file is filled in from the
task's and the database's own records after the run. Nothing here is simulated, and a manual
`nexus cycle` would not count.

**Status: not run yet.** Written 2026-12-07 15:30 IST, before the slot; readiness checked again
at 16:55–17:05 IST (below).

## Preflight (2026-12-07, about 15:10–15:30 IST, read-only)

| Check | Result |
|---|---|
| Task `\NEXUS AI daily cycle` | exists, `Ready`, next run 2026-12-08 02:00 |
| Trigger | daily at 02:00 (start boundary 2026-12-06T02:00+05:30) |
| Power conditions | start only on AC power: yes; stop on battery: yes; wake to run: yes; start when available: yes. **Not changed.** |
| Logon type | `InteractiveToken`: runs only while the owner is signed in (locked is fine, signed out is not) |
| Action | `run_nexus_task.ps1 -Command cycle`, i.e. `uv run --no-sync nexus cycle --scheduled` |
| Previous runs | cycle #1, slot 2026-12-07, ran at 08:34 IST as a catch-up (the 02:00 slot was skipped on battery), succeeded, 39 jobs. The task's "Last Run Result 1" for that run came from the old inline wrapper (fixed in `a7b2511`) |
| Power now | on mains (`BatteryStatus` 2, 100 %) |
| Docker | up (started 15:13 by NEXUS's `ensure_docker`); the cycle starts it itself if it is down |
| Database | `nexus doctor`: quick_check ok, audit chain intact |
| Backups | 9 kept, newest 2026-12-07 04:51 UTC; retention `NEXUS_BACKUP_KEEP` = 14 |
| Disk | 61 GB free on F: |
| AI providers | Ollama up; Gemini and Groq healthy, no cooldown; quota scope `provider` |
| GitHub | `pytest -m live` (read-only) passed |
| Queue | 0 queued, 0 running |
| Auto-recover | `NEXUS_CYCLE_AUTO_RECOVER=false` (unchanged) |

### Second readiness check (2026-12-07, 16:55–17:05 IST, read-only)

| Check | Result |
|---|---|
| Task | `Ready`, next run 2026-12-08 02:00; start only on AC: yes, stop on battery: yes, wake to run: yes (read, not modified) |
| Power now | on mains (`BatteryStatus` 2, 90 %; Kernel-Power 105 at 16:29:52 `AcOnline=true`) |
| `nexus doctor` | database OK (quick_check, audit chain); newest backup 6.6 h old, 9 kept; queue 0/0; Docker reachable; Ollama up; 0 approvals waiting; 62 GB free |
| Wrapper | **changed today** (see REAL_REBOOT_VERIFICATION, "Investigation"). The task's action line is unchanged. The script it runs now writes the cycle's output to `data\logs\scheduler-cycle.log` and its own start/signal/end lines to `data\logs\scheduler.log`. Dry run of the cycle path with a stand-in `uv` in a scratch folder: arguments `run --no-sync nexus cycle --scheduled`, exit code 2 passed through, start and end lines written. The real cycle was **not** run |
| Health check | the real task, started on demand at 16:56: result 0, `"status": "ok"` |

What the owner needs to do: keep the laptop **plugged in and signed in** (locking it is fine)
at 02:00. If it is on battery, Windows skips the slot by design and the criterion stays open.

## Result

To fill in from the records after the run:

```powershell
Get-ScheduledTask 'NEXUS AI daily cycle' | Get-ScheduledTaskInfo
```
```powershell
Get-Content F:\Nexus\data\logs\scheduler.log -Tail 10
```
```powershell
Get-Content F:\Nexus\data\logs\scheduler-cycle.log -Tail 40
```
```powershell
uv run nexus doctor
```
```powershell
uv run nexus audit-verify
```

| Item | Value |
|---|---|
| Task LastRunTime / LastTaskResult | |
| Wrapper `start` / `end` lines | |
| Cycle id, trigger, scheduled_slot | |
| Started / finished (UTC) | |
| Backup file, size, verified | |
| Jobs planned / succeeded / failed / deferred | |
| Scans completed / failed / skipped | |
| Notifications created / delivered | |
| Agent goals executed | |
| Memory changes | |
| Audit chain after the run | |
| On time? (started within the slot, not a catch-up) | |
| **Overall** | |
