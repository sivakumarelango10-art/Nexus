# Scheduled cycle, slot 2026-12-08 02:00 IST

Acceptance criterion 23 ("An on-time 02:00 run") is verified only by the Windows task starting
the cycle on its own, at its slot, under its real settings. This file is filled in from the
task's and the database's own records after the run. Nothing here is simulated, and a manual
`nexus cycle` would not count.

**Status: ✅ passed.** The task started the cycle on its own at 02:00:01 IST on 2026-12-08 and it
succeeded at 02:07:54 IST. Checked from the records at about 02:10 IST (Result, below).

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
| Task LastRunTime / LastTaskResult | 2026-12-08 02:00:01 IST / **0**; missed runs 0; next run 2026-12-09 02:00 |
| Wrapper `start` / `end` lines | start 02:00:02.7 IST (pid 34480, interactive session 1); end 02:07:54.7 IST, 472 s, **exit 0**, console handler installed |
| Cycle id, trigger, scheduled_slot | #2, `scheduled`, `2026-12-08`; **one** row for the slot (no duplicate) |
| Started / finished (UTC) | 2026-12-07 20:30:03.9 / 20:37:54.4 (02:00:03.9 / 02:07:54.4 IST); log ends `{"cycle_exit": 0}` |
| Backup file, size, verified | `nexus-20261207-203003.db`, 2,322,432 bytes, present in `data/backups/`; 11 kept, none removed; `nexus doctor` quick_check ok |
| Jobs planned / succeeded / failed / deferred | 8 / 8 / 0 / 0 (discover 1, scan 5, agents 1, merge_pending 1); 0 retried, 0 stopped; queue 0 queued, 0 running afterwards |
| Scans completed / failed / skipped | 5 finished: 3 succeeded, 2 empty repositories (skipped by design), 0 failed. Docker engine reachable, not restarted |
| Notifications created / delivered | 2 created (#46 `cycle_started` INFO, #47 `cycle_completed` SUCCESS), both in the dashboard's notification centre. No external delivery, by the owner's routing: desktop starts at WARNING, email and Telegram at ERROR. Nothing at WARNING or above was raised |
| Agent goals executed | 1 `repair` goal, succeeded (audit `agent.goal_created`, `agent.task_started`, `agent.task_succeeded`, `agent.goal_succeeded`) |
| Memory changes | none recorded in the audit during the run; `nexus doctor`: 16 entries, all embedded |
| Audit chain after the run | `nexus audit-verify`: chain OK, 592 entries |
| On time? (started within the slot, not a catch-up) | **yes**: task fired at 02:00:01, the cycle row started 02:00:03.9 |
| Task settings after the run | Ready; AC-only true, stop on battery true, wake true, IgnoreNew, PT6H, trigger 02:00 daily: unchanged |
| API / dashboard | `:8765/api/health` 200, `:3000` 200 |
| **Overall** | **✅ criterion 23 passes.** `nexus doctor` overall WARN only for fleet freshness (38 fresh, 4 not fresh), which is not part of this criterion |
