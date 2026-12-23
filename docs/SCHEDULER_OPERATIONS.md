# Scheduler operations

The daily cycle is what makes NEXUS autonomous. This page covers registering it, its rules,
reading its results, and recovering from missed or interrupted runs. Alerts are covered in
[NOTIFICATIONS](NOTIFICATIONS.md) and backups in [BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md).

## 1. What one cycle does

`uv run nexus cycle` (the scheduled task adds `--scheduled`) runs these steps:
1. Takes the cycle lock and writes a `cycle_runs` row (`running`, process id, 30 s heartbeat).
   If another cycle holds the lock, this one is recorded as `skipped` (exit code 3).
2. **Integrity check** of the database and the audit hash chain. On failure the cycle stops
   before doing any work and raises a CRITICAL `db_integrity` alert. Restore from a backup
   ([BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md)).
3. **Backup** of the database. A failed backup raises an alert but doesn't stop the cycle.
4. Log rotation, then the **daily contribution check** (section 8), which is repeated after the
   work in step 7.
5. **Plan** the day's work: up to `NEXUS_DAILY_SCAN_LIMIT` scans (oldest first), merge checks for
   open NEXUS pull requests, and the weekly idea step. The weekly step only *requests* a new
   project; creating it waits for your approval.
6. **Docker preflight.** If Docker Desktop is not running and `NEXUS_DOCKER_AUTOSTART=true`,
   NEXUS starts it and waits up to `NEXUS_DOCKER_START_WAIT_S` (240 s). If Docker still isn't
   available, scans are **postponed**, not failed: each scan job goes back to the queue without
   spending a retry, and a "Docker is not running: scans postponed" alert is raised.
7. **Worker:** runs the queue until it is idle.
8. **Report:** records the summary and raises the result alert ("finished", "finished with N job(s)
   postponed", "N scan(s) failed" …).

Missed and interrupted runs are detected by the separate health check (section 5), which also
runs at the start of each cycle.

Exit codes, which the Windows task shows as *Last Run Result*:

| Code | Meaning |
|---|---|
| 0 | Every job succeeded |
| 1 | The cycle failed, or jobs failed |
| 2 | Finished, but work was postponed (Docker unavailable) |
| 3 | Skipped: another cycle was already running |

The summary in `cycle_runs.summary` counts **jobs** (`succeeded`, `failed`, `deferred`) and
**scans** (`scans_ok`, `scans_partial`, `scans_failed`) separately. A scan job can finish its work
and still record a failed scan, and the report says so.

## 2. Register the scheduled tasks

```powershell
scripts\windows\register_daily_task.ps1 -At 00:10 -HealthCheckAtLogon -WakeToRun
```

This registers two per-user tasks. Both run `scripts\windows\run_nexus_task.ps1`, which runs the
command in its own hidden console, passes on NEXUS's exit code and writes UTF-8 logs:

| File | Contents |
|---|---|
| `data\logs\scheduler-cycle.log`, `data\logs\scheduler-health-check.log` | the command's own output, one file per command (since 2026-12-07 17:00 IST; earlier output is in `scheduler.log`) |
| `data\logs\scheduler.log` | one JSON line per wrapper event: `start` (time, pid, user, session, paths), `signal` (Windows sent the console `close`, `logoff`, `shutdown`, `ctrl_c` or `ctrl_break`), `skipped`, `end` (exit code, seconds, `timeout`, `error`, `previous_run_unfinished`) |

Exit codes besides NEXUS's own: `3` the same command's wrapper was already running, `5` the
health check could not check (database not ready, or a check failed), `124` the wrapper's time
bound was reached (cycle 21 000 s, health check 540 s, both below the task limits) and the process
tree was stopped, `125` the wrapper could not start the command (NEXUS folder or `uv` missing).

| Task | Trigger | Power | Limits |
|---|---|---|---|
| **NEXUS AI daily cycle** | daily at `-At` (keep equal to `NEXUS_CYCLE_TIME`) | **mains only**: `DisallowStartIfOnBatteries`, `StopIfGoingOnBatteries` (Windows defaults, never changed by NEXUS); `WakeToRun` when registered with `-WakeToRun` | 6 h (`PT6H`), `StartWhenAvailable`, `MultipleInstances=IgnoreNew` |
| **NEXUS AI health check** | at your sign-in (60 s delay) and when Windows wakes; no time-based trigger | battery allowed | 10 min |

To change only the command of existing tasks and keep their triggers and power settings:
```powershell
scripts\windows\update_task_action.ps1
```
It prints both tasks' settings before and after, so you can confirm the power policy was not touched.

Remove the tasks:
```powershell
Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle' -Confirm:$false
```
```powershell
Unregister-ScheduledTask -TaskName 'NEXUS AI health check' -Confirm:$false
```

## 3. When the cycle can run

- **Signed in.** The tasks use your interactive token, because the GitHub credential is in your
  Credential Manager. A locked screen is fine. After a restart nothing runs until you sign in.
- **On mains power.** The cycle does not start on battery, and a running cycle stops when the
  laptop is unplugged. This is deliberate and NEXUS never changes it. If a run is skipped for
  this reason, the missed-run check reports it and the next run catches up.
- **Awake, or allowed to wake.** `-WakeToRun` works only when the power plan allows wake timers
  (Settings → System → Power & battery). NEXUS does not change power plans.
- **A missed time catches up.** `StartWhenAvailable` runs the cycle as soon as the PC is next
  awake, signed in and on mains power.

## 4. Check on it

```powershell
uv run nexus doctor
```
The `scheduler` line shows the last cycle, postponed jobs, the Windows task's last result, and
whether the PC is on battery now. The same report is on the dashboard (Overview → Platform health)
and at `GET /api/diagnostics`.

```powershell
Get-ScheduledTask 'NEXUS AI daily cycle' | Get-ScheduledTaskInfo
```
```powershell
Get-Content data\logs\scheduler-cycle.log -Tail 50
```
```powershell
Get-Content data\logs\scheduler.log -Tail 10
```
On the dashboard, Notifications → *Nightly cycle runs* lists each run with its summary.

## 5. Missed and interrupted runs

All times are Indian Standard Time (UTC+05:30, no daylight saving), whatever the PC's own
time-zone setting, and the dashboard and alerts show them on a 12-hour clock ("12:10 AM").

There is **one time-based schedule**: the daily cycle at 12:10 AM IST (owner request,
2026-12-23; the hourly check was removed). The health check runs at sign-in and when Windows wakes
from sleep or hibernation (the `NEXUS AI health check` task), every 5 minutes inside the running
API, and at the start of each cycle. It separates these cases:
- **Interrupted:** the process ended mid-run (restart, shutdown, crash). The row becomes
  `interrupted`, never `succeeded`. The lock is released, a `cycle_interrupted` alert is raised,
  and the run's leftover jobs are re-queued when their lease expires.
- **Unresponsive:** the process exists but its heartbeat is older than `NEXUS_CYCLE_STALE_MINUTES`.
- **Failed:** the cycle ended with an error (`cycle_failed` alert).
- **Missed:** no cycle started in `[slot − 5 min, slot + NEXUS_CYCLE_GRACE_HOURS]`. Reported once
  per day, for at most the last 7 days and only after monitoring began. A gap between heartbeats
  (sleep) is recorded in the run summary.

What Windows cannot do: a PC that is shut down or hibernated at 12:10 AM cannot run anything (wake
timers only wake from sleep), and the tasks run only while you are signed in. In those cases the
day is caught up as soon as the PC is on and you are signed in.

### Catching up

`NEXUS_CYCLE_AUTO_RECOVER` is **true** (since 2026-12-09, at the owner's request): a day whose
12:10 AM cycle was missed, failed or was cut off is repeated automatically. The health check (task
or API) starts the catch-up in its own process (`nexus health-check --recover`), so it is not cut
off by the health-check task's 10-minute limit. Its output goes to
`data/logs/scheduler-recovery.log` (opened in system-level append mode, so the API and the task
can both start catch-ups without overwriting each other); `scheduler.log` keeps only the task
wrapper's `start`/`end` lines. A catch-up runs only when all of these hold:
- The emergency stop (`data/STOP`) is off, and no cycle is running or holds the lock.
- No cycle for that day has succeeded.
- It is inside the catch-up window: after the grace period (missed) or at least
  `NEXUS_CYCLE_RETRY_MINUTES` after the day's last run ended (failed, interrupted), and no later
  than `NEXUS_CYCLE_CATCHUP_HOURS` after 12:10 AM.
- The day has used fewer than `NEXUS_CYCLE_RECOVERY_ATTEMPTS` catch-ups. Each attempt is claimed
  with an atomic `system_state` row (`cycle_recovery:<date>#<n>`) before it starts, so two
  processes can never run the same attempt.
- The PC is on mains power or has at least `NEXUS_CYCLE_RECOVER_MIN_BATTERY` % charge, and (with
  `NEXUS_CYCLE_RECOVER_NEEDS_INTERNET`) can reach the GitHub API host. Otherwise it waits, says so
  once (`Catch-up cycle is waiting`) and the next check tries again.

If Windows starts the 12:10 AM task late (after sleep) for a day a catch-up already completed, the
cycle is recorded as `skipped` and does nothing: a day's work never runs twice. A day that used
every attempt raises `Catch-up cycle gave up`; a day that could not be caught up before the window
closed raises `Missed cycle could not be caught up`. Every catch-up is audited
(`cycle.recovery.auto_requested`, `cycle.recovery.started`).

To catch up by hand, run a cycle yourself (`uv run nexus cycle`) or the guarded catch-up
(`uv run nexus health-check --recover`). On the dashboard: Notifications → *Missed-run recovery*
→ *Run missed cycle*; it asks for a second click, needs the API token (added by the dashboard
server), is audited and is limited to one request per 2 minutes. The Overview's *Nightly cycle*
dial shows the next run, the last run and the catch-up state.

To turn automatic catch-up off, set `NEXUS_CYCLE_AUTO_RECOVER=false` in `.env`. To change the
health-check task's triggers (backup first, `-WhatIf` to preview):
```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\update_health_check_triggers.ps1 -Root F:\Nexus
```

## 6. Recover interrupted jobs

Jobs hold a lease while running. When a worker dies, the lease expires and the next
`nexus worker` or `nexus cycle` re-queues the job, up to its retry limit. A job postponed because
Docker was down keeps its retry budget and shows `deferred: …` in `nexus jobs`. To run the queue
now:
```powershell
uv run nexus worker
```
To cancel one job (a running scan stops before its next step):
```powershell
uv run nexus jobs --cancel 123
```

## 6a. After a restart or power loss

Nothing needs doing by hand. What runs after Windows starts again:

| When | What it recovers |
|---|---|
| Sign-in (health-check task, then every 5 min from the API) | A cycle whose process is gone → `interrupted` + `cycle_interrupted` alert. A discovery run left `running` → `interrupted`. |
| First worker or cycle | Jobs whose lease ran out → `queued` again (a job whose lease is still valid waits until it expires, at most 1 h). Scans cut off mid-run → `failed` (interrupted). Repairs cut off while generating or verifying for over 6 h → `failed`, finding reopened. Agent tasks whose lease ran out → re-run from their checkpoint (or `failed` when out of attempts), their clone locks released. |
| Every publish and merge | Re-checked against the stored state: a repair already `pr_opened` or `merged` is never published or merged again. |

### Simulated restart drill (2026-12-07)

**This was a simulation, not a Windows reboot.** It ran on a copy of the live database (SQLite
backup API, live file untouched; copy deleted afterwards). Desktop alerts and auto-recovery were
off, and any GitHub call would have failed the drill. Into the copy it injected what a power
loss leaves behind, then ran the sign-in health check exactly as the scheduled task does
(`uv run --no-sync nexus health-check`) and the worker's start-up recovery.

| Check | Result |
|---|---|
| Database integrity (`PRAGMA integrity_check`) | `ok` |
| Cycle running with a dead process | `interrupted` ("ended without finishing (Windows shutdown or restart, crash…)"); never `succeeded`; no rerun (auto-recover off) |
| Discovery run left `running` | `interrupted` |
| Job with an expired lease / with a valid lease | re-queued ("lease expired; requeued from last checkpoint") / left running until the lease ends |
| Scan row left `running` | `failed`, "interrupted: the worker stopped before this scan finished" |
| Repair cut off while `generating` (7 h old) | `failed`; its finding back to `open` |
| Agent task, 1 of 3 attempts / 3 of 3 | `ready` (re-run from its checkpoint) / `failed` (no attempts left) |
| Agent clone lock held by the dead task | released (0 left) |
| Publish and merge replayed for both merged repairs | all 4 refused before any GitHub call (0 calls); PR numbers and merge SHAs unchanged |
| API `/api/health` on the recovered copy | `status ok`, `database ok` |
| Audit chain | OK, 537 → 542 entries (the recovery steps are audited) |

`nexus doctor` on the copy reported `backups` and `scheduler` as failing. Both are correct for that
copy: its scratch folder has no backups, and its newest cycle was the injected interrupted one.

### Verifying a real reboot

One real restart has been checked so far (2026-12-07 13:14, NEXUS idle). NEXUS came back intact,
but the sign-in health check ended with 0xC000013A and left no output, so the check is not
passed. Full record: [operations/REAL_REBOOT_VERIFICATION.md](operations/REAL_REBOOT_VERIFICATION.md).
Since then `run_nexus_task.ps1` writes a JSON `start` line before each scheduled command, a
`signal` line when Windows sends the console a control event, and an `end` line with the exit
code in a `finally` block, all in `data/logs/scheduler.log`. A run Windows kills leaves a `start`
(and usually a `signal`) without an `end`, and the next run reports it as
`previous_run_unfinished`. The investigation of the 0xC000013A result and the test plan for the
next restart are in the reboot report.

Plan for the next restart, with nothing running that matters
(no cycle, no repair goal; check with `uv run nexus jobs` and `uv run nexus agents status`):

1. Before: `uv run nexus backup`, `uv run nexus audit-verify` (note the entry count),
   `uv run nexus doctor`.
2. Restart Windows (Start → Power → Restart), sign in, wait 2 minutes for the health-check task.
3. After:
   ```powershell
   uv run nexus doctor
   ```
   ```powershell
   uv run nexus audit-verify
   ```
   ```powershell
   Get-ScheduledTask 'NEXUS AI health check' | Get-ScheduledTaskInfo
   ```
   ```powershell
   Get-Content F:\Nexus\data\logs\scheduler.log -Tail 5
   ```
   Expect: database OK and the audit chain continuing from the noted count; the health-check task
   ran at sign-in with result 0, with a `health-check` `start` and `end` (`"exit":0`) line; API and dashboard up (`scripts\windows\start_nexus.ps1
   -CheckOnly`); no job `running` without a live worker after its lease; the daily task still
   *Start only if on AC power*, next run 00:10.
4. Optional, for leftover work: restart while `uv run nexus worker` is processing a scan, then
   check after the reboot that the scan's job is re-queued once its lease expires and runs again,
   with no duplicate job.

## 7. Settings

| Setting | Default | Meaning |
|---|---|---|
| `NEXUS_CYCLE_TIME` | `00:10` | Scheduled slot in IST (keep in step with the task's `-At`) |
| `NEXUS_CYCLE_GRACE_HOURS` | `1` | How late a start still counts as on time |
| `NEXUS_CYCLE_CATCHUP_HOURS` | `23` | Last moment a catch-up may run (11:10 PM for 12:10 AM) |
| `NEXUS_CYCLE_STALE_MINUTES` | `20` | Heartbeat age that counts as unresponsive |
| `NEXUS_CYCLE_AUTO_RECOVER` | `true` | Repeat a missed, failed or interrupted day automatically |
| `NEXUS_CYCLE_RECOVERY_ATTEMPTS` | `3` | Catch-ups per day at most |
| `NEXUS_CYCLE_RETRY_MINUTES` | `30` | Pause after a failed or interrupted run |
| `NEXUS_CYCLE_RECOVER_MIN_BATTERY` | `50` | Battery % needed off mains (`101` = mains only) |
| `NEXUS_CYCLE_RECOVER_NEEDS_INTERNET` | `true` | Wait for a connection before catching up |
| `NEXUS_DAILY_SCAN_LIMIT` | `5` | Scans planned per cycle |
| `NEXUS_DAILY_CHECK` | `true` | Daily contribution check (section 8) |
| `NEXUS_MONITOR_HOURS` | `6` | Scan an allowed repository again after this long (section 9); `0` = off |
| `NEXUS_MONITOR_DAILY_SCANS` | `12` | Monitoring scans per IST day at most |
| `NEXUS_DOCKER_AUTOSTART` / `NEXUS_DOCKER_START_WAIT_S` | `true` / `240` | Docker preflight |

All settings: [CONFIGURATION](CONFIGURATION.md).

## 8. Daily contribution check

Owner request (2026-12-23): at 12:10 AM IST, check that there is a real GitHub contribution every
day. It replaces the evening commit guard, which wrote a log file to a private repository only to
have a commit.

- **When:** the daily cycle asks GitHub before it plans its work and again when the work is done.
  While the day is still open, the API's loop asks again at most every 30 minutes.
  `uv run nexus contribution` asks now, `uv run nexus contribution history` shows the record.
- **What counts:** commits GitHub counts for you (on a default branch) and pull requests you
  opened, in that IST day. One fixed, read-only GraphQL query.
- **If there is none yet:** the cycle does its normal work: scan, find a real problem or a useful
  improvement, fix it, run the checks, push it. There are no empty commits, no filler and no
  backdating. If nothing worth changing exists, or NEXUS may not publish it, the day ends as
  missed and you are told once.
- **A pushed `nexus/*` branch does not count by itself.** GitHub counts it once a pull request is
  opened or it reaches the default branch. On a real repository opening the pull request waits for
  you in every mode, so NEXUS cannot make a counted contribution there without your approval
  ([AUTONOMY](AUTONOMY.md)).
- **Record:** one row per day in `system_state` (`contribution:YYYY-MM-DD`): `fulfilled`,
  `pending` (with the reason), `waiting` (GitHub not reachable) or `missed`. Every change of state
  is audited (`contribution.*`).
- **PC off or offline:** the day stays open. The catch-up runs the cycle once the PC is back
  (section 5), and it checks first, so nothing is done twice. Days that ended while the PC was off
  get their final answer from GitHub, up to a week back.
- **Emergency stop:** the check keeps reading and recording; NEXUS changes nothing.

A PC that is off cannot work. For contributions on such days NEXUS would have to run on an
always-on machine; the setup is the same there ([DEPLOYMENT](DEPLOYMENT.md)).

## 9. Monitoring between the checks

While the API runs, its 5-minute loop does at most one of these, and only when no cycle or worker
is active, the emergency stop is off and the battery is not low:

1. start a worker for queued work that is due (after a restart, or once the internet is back);
2. publish verified fixes that were finished offline (section 10);
3. start one repair per repository and day where the newest scan found something and the
   repository's mode lets NEXUS prepare patches;
4. scan again the allowed repository that changed, or that waited longest, once its last scan is
   older than `NEXUS_MONITOR_HOURS`.

It adds no permissions: `NEXUS_SCAN_ALLOWLIST`, the autonomy mode and all limits apply as always.

## 10. Working offline

| Part | Offline | Back online |
|---|---|---|
| AI | After one failed call every cloud provider is skipped for a minute, and Ollama answers. An offline PC is not counted as the provider's outage | Cloud providers are used again where the privacy rules allow them |
| Scans, fixes, tests | Go on with the managed local copy (Docker images and cached dependencies must already be there). A repository without a local copy waits | The copy is brought up to date before the next scan |
| Discovery, merges, approved actions | Go back to the queue without using up a retry | Run within about 10 minutes |
| Verified fixes | Kept as proposals: `waiting for the internet: …` | Published after every check runs again. If the default branch moved, the fix is dropped and the finding reopened; nothing is ever forced |

A cloud provider that answers "no credit left" (402) is asked again after an hour, and one that
answers "too many requests" (429) after the pause it asks for, also across restarts.
