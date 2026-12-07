# Real reboot verification

Acceptance criterion 24 ("Reboot / sign-out survival") needs evidence from a real Windows
restart, not a simulation. The simulated restart drill on a copy of the database is in
[SCHEDULER_OPERATIONS §6a](../SCHEDULER_OPERATIONS.md). This file records real restarts only.

## Restart 1: 2026-12-07 13:14 IST (07:44 UTC)

**Who restarted:** not NEXUS and not a Claude Code session. The restart came between two working
sessions. Windows records it as a normal restart: Kernel-Power event 109 "Power Action Reboot,
Reason: Kernel API" at 13:14:10. Kernel-Boot event 20 at 13:14:34 says "The last shutdown's
success status was true". It was not a crash or a power loss.

**NEXUS state at the moment of the restart:** idle. The last audit entry before it is #541
`worker.finished` at 06:27 UTC (11:57 IST). The next is #542 `scan.started` at 09:45 UTC
(15:15 IST), my own rescan after the restart. There was no cycle, job, scan, repair or agent
goal in flight. So this restart **did not exercise recovery of interrupted work**: that is
covered only by the simulated drill.

### Timeline (Windows event logs, `startup.log`, Task Scheduler)

| Time (IST) | Event | Source |
|---|---|---|
| 13:14:01 | user sign-out | Winlogon 7002 |
| 13:14:10 | restart starts (Power Action Reboot) | Kernel-Power 109 |
| 13:14:34 | Windows starts; previous shutdown clean | Kernel-General 12, Kernel-Boot 20 |
| 13:15:02 | user signs in | Winlogon 7001 |
| 13:15:04 | task "NEXUS AI health check" starts (sign-in trigger) | `Get-ScheduledTaskInfo` LastRunTime |
| 13:18:38 | API (port 8765) and dashboard (port 3000) started, healthy | `data/logs/startup.log` (the "NEXUS AI" Startup-folder shortcut) |
| later | health-check task result **0xC000013A** (STATUS_CONTROL_C_EXIT); nothing in `scheduler.log` | `Get-ScheduledTaskInfo` LastTaskResult |

The Task Scheduler history log (`Microsoft-Windows-TaskScheduler/Operational`) is turned off on
this PC, so the task's own end time and the reason Windows stopped it are not recorded anywhere.
I did not turn the log on: that is a Windows setting and the owner's call.

### Checks, run at 15:10–15:45 IST on the same boot

| # | Check | Result | Evidence |
|---|---|---|---|
| 1 | Windows startup completed | ✅ | boot 13:14:34, sign-in 13:15:02 |
| 2 | NEXUS backend starts | ✅ | `startup.log` 13:18:38: API started, healthy |
| 3 | Database opens | ✅ | `nexus doctor`: database OK |
| 4 | Integrity check passes | ✅ | SQLite `quick_check` ok |
| 5 | Dashboard loads | ✅ | `GET http://127.0.0.1:3000/` → 200 |
| 6 | API health | ✅ | `GET /api/health` → 200 |
| 7 | Docker becomes available | ⚠️ not by itself | Docker Desktop did **not** start at sign-in: its own autostart is off (`AutoStart: false`, disabled under Startup apps), an owner setting. NEXUS's own start path (`ensure_docker`, which the nightly cycle runs first) started it in **14.7 s** at 15:13 IST |
| 8 | Scheduler still enabled | ✅ | both tasks `Ready`; daily next run 2026-12-08 02:00 |
| 9 | Scheduled-task policy unchanged | ✅ | daily task: start only on AC power, stop on battery, wake to run, 02:00 daily (unchanged; read, not modified) |
| 10 | Agent goals recover correctly | ✅ (nothing to recover) | goals: 8 succeeded, 0 running |
| 11 | Interrupted tasks classified | ✅ (none) | agent tasks: 57 succeeded |
| 12 | Expired leases handled | ✅ (none) | jobs: 124 succeeded, 0 running |
| 13 | Stale locks released | ✅ | `agent_locks`: 0 rows |
| 14 | Queue state correct | ✅ | `nexus doctor`: 0 queued, 0 running |
| 15 | Interrupted repairs recovered | ✅ (none) | repairs: 2 merged |
| 16 | No duplicate PR | ✅ | fixture PRs: #1 and #2 only (`gh pr list --state all`) |
| 17 | No duplicate merge | ✅ | each merged once (2026-12-06) |
| 18 | Audit chain valid | ✅ | `nexus audit-verify`: OK, 541 entries (before my rescan) |
| 19 | Memory available | ✅ | `nexus memory stats`: 16 entries, all embedded |
| 20 | AI provider state | ✅ | `nexus doctor`: Ollama up (3 models); Gemini and Groq healthy, no cooldown |
| 21 | Notifications configured | ✅ | `nexus notify check`: dashboard and desktop, configuration OK |
| 22 | No credential exposed | ✅ | no GitHub or Telegram token pattern in `data/logs/` |
| 23 | Application usable | ✅ | dashboard and API answer; CLI commands above all ran |
| — | **Health check ran at sign-in with result 0** (the expectation written in SCHEDULER_OPERATIONS §6a before the restart) | ❌ **failed** | result 0xC000013A, no output |

### Verdict

**Criterion 24 is not verified.** The restart was real and NEXUS came back usable: data intact,
API and dashboard up, policy unchanged, no duplicate side effects. But the documented sign-in
health check did not complete, and the cause can't be found from the records available.
Running the same command by hand on this boot finished in 1.4 s with result 0, so it doesn't
hang by itself.

What changed because of it (commit after this report):
- `scripts/windows/run_nexus_task.ps1` now writes a `{"wrapper":"start",...}` line to
  `data/logs/scheduler.log` before the command, and `{"wrapper":"end","exit":N,...}` after it.
  A run that Windows stops leaves a "start" with no "end", plus its timestamps.
- Test `test_wrapper_leaves_a_trace_when_windows_stops_the_run`.

### To close criterion 24

The next restart (any restart, whenever the owner chooses) should be checked with
SCHEDULER_OPERATIONS §6a step 3, plus:

```powershell
Get-Content F:\Nexus\data\logs\scheduler.log -Tail 5
```

Expect a `start` and an `end` line for `health-check` with `"exit":0`. Leaving work in flight
(optional step 4) also tests recovery for real, not just on a copy.
