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

## Investigation of the 0xC000013A result (2026-12-07, 16:20–17:00 IST)

Nothing below needed a restart, and no Windows setting was changed. The Task Scheduler history
log stays off (the owner's setting). Both NEXUS tasks were read, not modified, apart from two
on-demand runs of the health check.

### What the records show

| Evidence | Source | What it says |
|---|---|---|
| The health-check PowerShell engine started at 13:15:14, ready 13:15:21 (pid 6924) | Windows PowerShell log, event 400; PowerShell/Operational 40961/40962 | The task did start, 19 s after sign-in |
| **No engine-stopped event (403) for that engine** | Windows PowerShell log | It did not end normally. A normal run of the same task at 16:30 logs both 400 and 403 (61 s apart) |
| Task result `0xC000013A` (STATUS_CONTROL_C_EXIT) | `Get-ScheduledTaskInfo` | The process ended because of a console control event (Ctrl+C, Ctrl+Break, its console closing, sign-out or shutdown) that nothing handled |
| No sign-out, shutdown or second sign-in after 13:15:02 | System log: Winlogon 7001/7002, Kernel-Power | Not a sign-out or shutdown |
| No crash or hang report for powershell, cmd, uv or python | Application log: Windows Error Reporting, Application Error / Hang | Not a crash |
| Nothing in `scheduler.log`, no NEXUS log line between 07:44 and 09:14 UTC | `data/logs` | The command printed nothing (it prints only when it finishes) |

### What it was not (tested, not assumed)

| Candidate | How it was ruled out |
|---|---|
| Task Scheduler stopped it (10-minute time limit, or "End") | Two temporary tasks (`NEXUS-diag-timelimit` with a 1-minute limit, `NEXUS-diag-stop` stopped by `Stop-ScheduledTask`), both deleted afterwards: **both end with `0x41306`**, not `0xC000013A` |
| NEXUS or the health check failed | A NEXUS failure is an exit code (1, 4, 5…), not an NTSTATUS. `nexus health-check` never touches Docker |
| The task, wrapper, working directory, identity or `uv` path is wrong | The same task started on demand at 16:30:54 (`Start-ScheduledTask`, same action, same user `ELANGO\sivak`, interactive, session 1): result `0x0` in 61.7 s (60 s planned delay + 1.4 s check). Again at 16:56 with the new wrapper: `0x0`, start and end lines written |
| Docker not ready | The check reads only the database, and Docker is not involved (test `test_health_check_does_not_need_docker`) |

**What remains** is a console control event delivered to the task's console during the first
minutes after sign-in, while the session was still starting (Windows Update, WSL, the TPM
service and the startup apps were all starting between 13:15 and 13:18). The Windows logs
available here do not say which event or what sent it, so this report does not name a cause.

### What changed so that the next restart answers the question

`scripts/windows/run_nexus_task.ps1` (behaviour tested by `tests/unit/test_task_wrapper.py`,
which runs the real script on Windows):

- **Records the event.** A console handler writes `{"wrapper":"signal","event":"close"|
  "logoff"|"shutdown"|"ctrl_c"|"ctrl_break",...}` the moment Windows sends one. Ctrl+C and
  Ctrl+Break are ignored (nobody types into a scheduled task); close, logoff and shutdown
  can't be refused, so that line is the last thing written.
- **Shields the command.** The NEXUS command runs in its own hidden console, so an event sent
  to the wrapper's console does not reach it (tested: Ctrl+C and Ctrl+Break sent to the
  wrapper, and the command still finishes with exit 0).
- **Start line with context:** time, pid, user, session, interactive or not, working directory,
  NEXUS folder, `uv` path, output file, delay and timeout. **End line in a `finally` block:**
  exit code, seconds, child pid, timeout or wrapper error.
- **Bounded:** health check 540 s and cycle 21 000 s (each below its task's own limit, so the
  end line is still written). After that, the whole process tree is stopped and the exit code
  is 124.
- **One run per command:** a second wrapper of the same command records `skipped` and exits
  3. The lock is scoped to the NEXUS folder.
- **Unfinished runs are reported.** The next run's end line carries
  `previous_run_unfinished` (pid, time, last line) when an earlier run left a start with no end.
- **Bad setup is reported, not crashed:** a missing NEXUS folder, `uv` not found, or no
  `USERPROFILE` gives exit 125 with the reason. A missing folder's trace goes to
  `%LOCALAPPDATA%\NEXUS\scheduler-wrapper.log`.
- **Logs that cannot block each other.** `cmd`'s `>>` keeps its file open with read-only
  sharing for the whole run (measured), so while one command ran, every other write to
  `scheduler.log` failed silently. The wrapper's and the handler's lines would have been lost,
  and a sign-in check during a long cycle could not have logged at all. Each command's output
  now has its own file (`scheduler-cycle.log`, `scheduler-health-check.log`), and
  `scheduler.log` holds only the wrapper's lines, written with shared access.

`nexus health-check` itself: it waits for the database (3 tries, 5 s apart), then reports
`{"status":"not_ready","component":"database",…}` with exit 5. A check that fails part-way gives
`"status":"check_failed"` with the error, also exit 5. Before, both cases printed all-zero counts
and exit 0, the same as a healthy system. A slow or locked database is reported as "not ready",
never as corruption.

The task definitions did not change: same action line, trigger, power conditions and limits.
The wrapper script is what changed.

### Safe real-restart test plan (needs the owner's go-ahead; NEXUS never restarts Windows)

1. Before: `uv run nexus doctor` and `uv run nexus audit-verify` (both should be OK). Note the
   time. Optional, to test real recovery: leave a scan running (`uv run nexus scan Clock`).
2. Restart from the Start menu, sign in as usual, and wait 5 minutes.
3. Collect (read-only):

   ```powershell
   Get-Content F:\Nexus\data\logs\scheduler.log -Tail 8
   Get-Content F:\Nexus\data\logs\scheduler-health-check.log -Tail 2
   Get-ScheduledTaskInfo -TaskName 'NEXUS AI health check' | Select LastRunTime, LastTaskResult
   uv run nexus doctor; uv run nexus audit-verify; uv run nexus jobs --limit 5
   ```

4. **Pass:** a `start` and an `end` line for `health-check` with `"exit":0`, task result 0,
   `"status": "ok"` in the output file, and the 22 checks in the table above again.
   **If it fails again,** the `signal` line (or `previous_run_unfinished` on the next run)
   names the event, and that is the evidence to fix it.

Criterion 24 stays **pending** until that restart passes.

### One-shot evidence collector (installed and tested 2026-12-07 18:45 IST)

`scripts/windows/collect_restart_evidence.ps1` does step 3 by itself at the first sign-in after
the restart, so the evidence is collected the same way every time and nothing depends on
someone remembering a command list.

| Mode | What it does |
|---|---|
| `-Arm` | records the current boot time in `data\evidence\restart-armed.json` and puts a per-user Startup shortcut, *NEXUS restart evidence (one-shot)*, in place. The scheduled tasks are not touched. |
| (shortcut, no flag) | exits at once unless it is armed **and** the boot time is newer than the armed one. Otherwise it waits (at most 10 min) for the sign-in health check's `end` line, waits 30 s more for the API and dashboard, and writes `data\evidence\restart-<time>\evidence.json`. Then it disarms itself: the arm file becomes `.done`, the shortcut is deleted. |
| `-Test` | collects now into `restart-test-<time>`, leaving any arming in place |
| `-Disarm` | removes the shortcut and the arm file |

The evidence file holds:
- the boot time before and after the restart;
- every wrapper line since boot: health-check starts and ends, exit codes, any `signal`,
  `skipped` or `previous_run_unfinished` line;
- the last `"status"` line of `scheduler-health-check.log`;
- for both tasks: last run and result, next run, AC-only, stop on battery, wake, instance
  policy, time limit, triggers and action;
- `nexus doctor`, `nexus audit-verify` and `nexus jobs` output with their exit codes;
- HTTP status of `/api/health` and the dashboard;
- whether Docker is running.

It is read-only. It never changes a task, never restarts or stops anything and never syncs the
environment (`test_restart_evidence_collector_is_read_only_and_one_shot`).

Tested without a restart:
1. `-Test` run (13 s): API 200, dashboard 200, Docker running, doctor exit 0 (WARN for the
   old task result), audit chain OK, the 2 health-check runs of this boot both exit 0. Both
   tasks' settings were read back unchanged: daily cycle AC-only, stop on battery, wake,
   IgnoreNew, PT6H.
2. `-Arm`, then a run on the same boot: exits in 1 s, collects nothing, stays armed.
3. `-Disarm`: shortcut and arm file removed.
4. The post-restart branch, with the arm file's boot time set to the day before: collected,
   then disarmed itself (shortcut gone, `.done` written). That output was renamed
   `restart-simulated-branch-test-*` so it can never be read as real restart evidence.

## Restart 2: 2026-12-08 02:18 IST, controlled (criterion 24 retest)

**Who restarted:** the Claude Code session, under the owner's written authorisation ("after
criterion 23 passes"), once criterion 23 had passed. Graceful: `shutdown /r /t 0 /d p:4:1`,
**no `/f`**, after a 5-minute cancellable countdown. NEXUS was idle (queue 0/0, checked again
by the countdown right before the command). The countdown's log is
`data/evidence/restart-countdown.log`; the collector's output is
`data/evidence/restart-20261208-091747/evidence.json` (both local, not in Git: `data/` is
ignored).

### Timeline (records only)

| Time (IST) | Event | Source |
|---|---|---|
| 02:12:40 | collector armed (`boot_before` 2026-12-07 13:14:33) | `restart-armed.json(.done)` |
| 02:12:54 | countdown starts; warning #48 sent: desktop `sent`, email `sent`, Telegram `sent` | `restart-countdown.log`, `notification_deliveries` |
| 02:18:05 | final check OK (queue idle); `shutdown /r /t 0` (no `/f`), exit 0 | `restart-countdown.log`; User32 1074 (shutdown.exe) |
| 02:18:11 | user sign-out | Winlogon 7002 |
| 02:18:22 | Power Action Reboot | Kernel-Power 109 |
| 02:18:45 | Windows starts; "last shutdown's success status was true" | Kernel-Boot 20, Kernel-General 12 |
| 02:18–07:55 | **nobody signed in** (the sign-in tasks need a signed-in user) | Winlogon |
| 07:55:53 | sign-in (session 1) | Winlogon 7001 |
| 07:56:02 | health-check wrapper starts (pid 3164), sleeping its 60 s delay | `scheduler.log` start line |
| 07:56:47 | **the owner shuts the PC down from the Start menu** (Explorer, power off) | User32 1074 |
| 07:56:54 | sign-out; the health check, still in its delay, is cut off (no end line) | Winlogon 7002 |
| 09:03:35 | sign-in (session 2, after a Fast Startup boot: `HiberbootEnabled` 1, so the boot time stays 02:18:44) | Winlogon 7001 |
| 09:03:48 | health-check wrapper starts (pid 20056), sleeping its 60 s delay | `scheduler.log` start line; PowerShell 400 (no 403) |
| 09:04:07 | **console `close` event** to the wrapper (`"ignored": false`), 19 s after start; no end line | `scheduler.log` signal line |
| 09:03:36 / later | task result **0xC000013A** | `Get-ScheduledTaskInfo` |
| 09:07:04 | Startup apps run (3.5 min after sign-in): API, dashboard, collector | process start times |
| 09:17:39 | collector waited its full 10 min for an end line, collected, disarmed itself | `evidence.json`, `.done` |

### Checks

| # | Check | Result | Evidence |
|---|---|---|---|
| 1 | Restart was graceful, with warning and cancel path | ✅ | countdown log; warning #48 delivered on 3 channels; no `/f`; clean shutdown (Kernel-Boot 20) |
| 2 | Windows restart and sign-in times | ✅ recorded | boot 02:18:45; sign-ins 07:55:53 and 09:03:35 |
| 3 | Evidence collector completed | ✅ | `evidence.json` written 09:17:47; arm file → `.done`; shortcut removed |
| 4 | API recovered | ✅ | `/api/health` 200 (collector and a manual check) |
| 5 | Dashboard recovered (rebuilt before the restart) | ✅ | `:3000` 200 |
| 6 | Audit chain valid | ✅ | `audit-verify` OK, **592 entries, the same as before the restart**: nothing was audited after it |
| 7 | No duplicate jobs, scans, PRs, merges or publishing | ✅ | jobs 133, all `succeeded`, none created after the restart; one `cycle_runs` row per slot (2026-12-07, 2026-12-08); no audit entry after the restart, so no `github.*` action |
| 8 | No stuck or unexpectedly running jobs | ✅ | 0 queued, 0 running; `agent_locks` untouched |
| 9 | Scheduled task settings unchanged | ✅ | daily cycle: Ready, AC-only, stop on battery, wake, IgnoreNew, PT6H, 02:00 daily, same action; health check: same logon trigger, PT10M, same action |
| 10 | Database | ✅ | quick_check ok |
| 11 | Docker | ⚠️ not running | Docker Desktop's own autostart is off (owner setting, as in restart 1); the cycle starts it itself |
| — | **Sign-in health check ran with result 0** (the pass rule written before the restart) | ❌ **failed** | 2 starts, **0 ends**; run 1 cut off by the owner's shutdown; run 2 got a console `close` event at 09:04:07, result 0xC000013A |

`nexus doctor` at collection: FAIL only for Docker, WARN for "on battery now" and fleet
freshness. The PC was on battery at 09:17; the daily task needs mains power at 02:00.

### Verdict

**Criterion 24 is still not verified.** NEXUS itself came back intact, with no duplicate side
effect, but the documented sign-in health check again did not finish. This time the wrapper's
handler named the event: **CTRL_CLOSE_EVENT**, meaning the console window that the task's
`powershell.exe` runs in was closed. It was not Ctrl+C, not a sign-out or shutdown (09:04), and
not Task Scheduler (that gives 0x41306).

### Cause (confirmed 2026-12-08 09:22 IST, without a restart)

- The default terminal is "Let Windows decide" (`HKCU\Console\%%Startup` present with no
  values), which on this build (Windows 11 26H2) hands new console programs in the signed-in
  session to **Windows Terminal**.
- **Measured:** starting the unchanged task on demand at 09:22:49 created `OpenConsole` and
  `WindowsTerminal` processes. Windows Terminal had a window titled
  `C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.exe`, despite `-WindowStyle Hidden`.
  That run was left alone and ended 0x0. Its end line reported the 09:03 run as
  `previous_run_unfinished` with `"event": "close"`.
- So at sign-in the check has a visible, closable window. Closing it sends CTRL_CLOSE_EVENT, and
  the task ends 0xC000013A. Both restarts match this. On-demand runs where nobody closes the
  window end 0x0.
- What closed the window at 09:04:07 is not recorded. A person closing an unexplained window at
  sign-in is the simplest explanation.

### Fix applied (2026-12-08 09:25 IST, owner approved)

- **Launcher:** the task now starts the same wrapper through `scripts/windows/run_hidden.vbs`
  (`wscript.exe //B //Nologo run_hidden.vbs powershell.exe …`, same arguments).
  - The launcher starts the program hidden (SW_HIDE), waits for it, and returns its exit code;
    it returns 126 if the program cannot start.
  - A console started hidden gets no window and is not handed to Windows Terminal (measured: no
    new `WindowsTerminal` or `OpenConsole` process).
- **Why not `conhost.exe --headless`:** it was tried first and rejected. It always returns 0 (a
  child exiting 7 gave 0), so the task's Last Run Result would no longer mean anything.
- **Done:**
  - Both task definitions were exported first to `data/backups/tasks/*-20261208-092543.xml`.
  - The action was then changed with `scripts/windows/update_task_action.ps1 -Only 'NEXUS AI
    health check'`. Before and after were printed: same logon trigger, PT10M, battery settings
    and wake. Only the action line changed.
  - The **daily cycle task was not changed** (same action, AC-only, stop on battery, wake,
    IgnoreNew, PT6H, 02:00).
- **Verified on demand through Task Scheduler (09:26:01):**
  - result **0x0**; wrapper start and end lines, `"exit": 0`, 61.5 s, console handler installed;
  - output `"status": "ok"`;
  - no new Windows Terminal or OpenConsole process.
- **Tests:**
  - `tests/unit/test_run_hidden.py` runs the real launcher: arguments with spaces and a trailing
    backslash passed exactly, exit codes 7 and 0 passed through, 126 when the program is missing.
  - `test_sign_in_check_starts_without_a_closable_window` checks both registration scripts.
- **Caveat:** VBScript is deprecated by Microsoft and planned to be off by default in a later
  Windows release. If `wscript.exe` disappears, the task ends with an error code (not silently
  0), and the fallback is a small compiled launcher with the same behaviour.

**Criterion 24 is still open.** The fix is verified on demand, but the pass rule is a sign-in
health check after a real restart (or at least a real sign-in) with result 0. That needs the
owner to restart, or sign out and in, and then check the evidence.

## Retest: 2026-12-09, real sign-in after a shutdown (criterion 24 passed)

Not arranged by NEXUS: the owner shut the PC down at night. Records only.

| Time (IST) | Event | Source |
|---|---|---|
| 00:19:23 | the owner powers the PC off from the Start menu (Explorer, "Other (Unplanned)") | User32 1074 |
| 00:19:31 | Fast Startup: the user session ends and the kernel hibernates (`HiberbootEnabled` 1, so the boot time stays 2026-12-08 02:18:44) | Kernel-Power 42; `powercfg /a` |
| 02:00 | the PC is off: the daily cycle cannot run (reported at 09:34, caught up at 10:01) | `cycle_runs`, notification #49 |
| 09:33:05 | power on | Kernel-General 1, Power-Troubleshooter 1 |
| 09:33:13 | **interactive sign-in, new session 3** | `Win32_LogonSession` (type 2); `query user` |
| 09:33:27 | health-check wrapper starts through `run_hidden.vbs` (`"session":3`, `"interactive":true`) | `scheduler.log` start line |
| 09:34:42 | **wrapper `end`, `"exit":0`, 74.9 s, console handler installed, no `signal` line** | `scheduler.log` end line |

### Checks

| Check | Result | Evidence |
|---|---|---|
| **Sign-in health check ran with result 0** (the pass rule) | ✅ | start and end lines above; output `"status": "ok"`, `"missed": 1` (the 02:00 slot, correct); task result 0 when read after the run |
| No Windows Terminal or closable window | ✅ | no `signal` line; the run finished |
| Doctor | ✅ no FAIL | database, backups, queue, Docker, AI, agents, memory, notifications, safety, disk OK; WARN for "on battery now" and fleet freshness (as in restart 2) |
| Audit chain | ✅ | `audit-verify` OK, 615 entries |
| API and dashboard | ✅ | `/api/health` 200, `:3000` 200 |
| No duplicates | ✅ | one `cycle_runs` row per slot (2026-12-07, 2026-12-08 scheduled; 2026-12-09 recovery); 141 jobs, all succeeded |

### Verdict

**Criterion 24 passed.** This was a real sign-out and sign-in across a power-off (Fast Startup),
the case the pass rule names ("a real restart, or at least a real sign-in"). A full restart was
already covered on 2026-12-08 02:18, where every check except this one passed.

Seen later the same morning, not part of criterion 24: the 10:00 hourly health check (new
trigger, see SCHEDULER_OPERATIONS §5) started the catch-up cycle, which succeeded, but its wrapper
had no `end` line; the 11:00 run reported it as `previous_run_unfinished`. Investigated the same
day (D-15 in FINAL_MISSION_PROGRESS): the wrapper had finished normally at 10:01:04 (Windows
PowerShell event 403), but the catch-up's output, written through an inherited handle that did
not append, overwrote its `end` line. Fixed: the catch-up now has its own, append-only log.

### Earlier note (superseded by the test plan above)

The next restart (any restart, whenever the owner chooses) should be checked with
SCHEDULER_OPERATIONS §6a step 3, plus:

```powershell
Get-Content F:\Nexus\data\logs\scheduler.log -Tail 5
```

Expect a `start` and an `end` line for `health-check` with `"exit":0`. Leaving work in flight
(optional step 4) also tests recovery for real, not just on a copy.
