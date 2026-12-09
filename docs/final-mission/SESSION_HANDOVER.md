# Session handover (final mission)

For whoever continues this work: a later Claude Code session, or the owner. Written
2026-12-07 late evening IST, before the 02:00 cycle and before the controlled restart. If the
Claude Code session that wrote this is no longer running, **nothing is being watched**: no
background observation is claimed after that point.

## Where things stand

| Item | State |
|---|---|
| Operational acceptance | 48 / 49. Criterion 23 **passed**. Criterion 24: controlled restart done 2026-12-08 02:18, **failed one check** (sign-in health check 0xC000013A after a console `close` event). Fix applied 09:25 (hidden launcher), verified on demand; **needs one real sign-out/sign-in or restart**, then check `scheduler.log` for a health-check `end` line with `"exit":0` and task result 0. See REAL_REBOOT_VERIFICATION, restart 2 |
| UI acceptance | 22 / 23 pass, 1 partial (UI-04), scored separately (`ACCEPTANCE_MATRIX.md`) |
| Code | 3D command centre `044af43`; Integrations, tier fix, leak gate, docs `971db53`; pushed, CI green |
| Tests | pytest 474 passed; vitest 26; Playwright 52 gates + perf + soak (`FUNCTIONAL_TEST_REPORT.md`) |
| Owner's running services | API on :8765 and dashboard on :3000 (started from the Startup shortcut). Do not stop them for tests: the e2e suite uses :8799 and :3100 |
| Release | **No `v0.1.0` tag.** It needs 49 / 49 and the owner's explicit approval |

## Step 1 (done): criterion 23 (after the 02:00 IST run on 2026-12-08)

**Passed**: see `docs/operations/CYCLE_2026-12-08_REPORT.md`. Kept below for the record.

The Windows task `\NEXUS AI daily cycle` starts by itself at 02:00 if the laptop is plugged in
and the owner is signed in (locked is fine). Do not start a cycle by hand: a manual or
simulated run does not count.

After it has finished (it usually takes 1–3 hours):

```powershell
uv run python scripts/cycle_evidence.py > $env:TEMP\cycle-2026-12-08.json
```

The script is read-only. Pass criterion 23 only if **all** of these hold:

1. Task `LastRunTime` is 2026-12-08 02:00 (a few seconds' delay is fine; a catch-up hours later is not).
2. `LastTaskResult` is 0, and the wrapper's end marker in `data/logs/scheduler.log` says exit 0.
3. Exactly one `cycle_runs` row for slot `2026-12-08` (no duplicate), `trigger` scheduled,
   status `succeeded`.
4. A new backup in `data/backups/`, the planned scans and jobs finished (none stuck in
   `running`), notifications delivered, audit chain still valid (`uv run nexus audit-verify`).
5. API and dashboard still answer; Docker was usable (or the cycle postponed scans honestly).
6. The task's settings are unchanged: AC-only, stop on battery, wake to run, IgnoreNew, PT6H.

Then fill in `docs/operations/CYCLE_2026-12-08_REPORT.md` ("Result") and row 23 of
`docs/ACCEPTANCE_MATRIX.md` with what the records say. If any check fails, record ❌ with the
reason. If the slot was skipped (battery, signed out), record that: criterion 23 stays open.

## Next step 2: criterion 24, the controlled restart (only after 23 passes)

**Started 2026-12-08 about 02:15 IST** by the Claude Code session, after criterion 23 passed:
checks done (queue idle, backup from the 02:00 cycle, audit chain OK 592, docs pushed with CI
green on `2701022`), production dashboard rebuilt, collector armed, warning sent to desktop,
Telegram and email, 5-minute countdown in a window titled "NEXUS restart countdown". Its log is
`data/evidence/restart-countdown.log` (it says whether the restart ran or was cancelled). The
Claude Code session ends with the restart: **nothing watches the machine after that**. The
collector writes `data/evidence/restart-<time>/evidence.json` after the next sign-in, and a new
session then does step 8 below.

The owner authorised one controlled restart after criterion 23 passes, with a graceful warning
and no forced closing. Procedure:

1. Check: no cycle, job, scan or migration running (`uv run nexus jobs`, `uv run nexus doctor`);
   fresh backup; `uv run nexus audit-verify` OK.
2. Commit and push all work; CI green.
3. Build the production dashboard (`npm run build` in `apps/dashboard`) so the restart comes up
   with the current UI. The running dashboard reads `.next`, so do this only now.
4. Arm the collector: `scripts/windows/collect_restart_evidence.ps1 -Arm`.
5. Warn on every channel at least 5 minutes ahead: terminal, desktop toast, Telegram and email
   (one WARNING event through `nexus.notify.service.notify`, which delivers to every enabled
   channel and records the receipts), with the restart time and how to cancel.
6. Count down 5 minutes. Cancelling (Ctrl+C in that terminal, or the owner saying stop) leaves
   everything as it was; then disarm with `-Disarm`.
7. Restart with `shutdown /r /t 0`, **without `/f`**. (`/t` above 0 implies `/f`, so the
   countdown is ours, not Windows'.) If an application blocks the shutdown, Windows keeps it
   open: abort and tell the owner. Never force it.
8. After sign-in, the collector writes `data/evidence/restart-<time>/evidence.json` by itself.
   A new session then checks it: sign-in health check result 0, API and dashboard up, audit
   chain valid, no duplicate jobs or PRs, task settings unchanged. Record the result in
   `docs/operations/REAL_REBOOT_VERIFICATION.md`, `OPERATIONAL_EVIDENCE.md` and row 24.

## Owner actions outstanding

1. **Rotate the Gmail app password** (it was exposed earlier): revoke it in the Google
   account, create a new one, then in a terminal run `uv run nexus keys set NEXUS_SMTP_PASSWORD`
   (hidden prompt). Then `uv run nexus notify check` and one TEST notification from the
   Integrations page. Never paste it into a chat or a command line.
2. Keep the laptop plugged in and signed in at 02:00.
3. A stale `nexus notify setup` wizard may still be waiting in a terminal tab: press Ctrl+C there.
4. Approve (or not) the `v0.1.0` tag once 49 / 49 is reached.

## Rules that still apply

- Never change the scheduled tasks' power, wake or schedule settings.
- Never commit secrets, never print the credential store, never force-push or rewrite history.
- `NEXUS_AI_QUOTA_SCOPE=provider` stays as it is. `NEXUS_CYCLE_AUTO_RECOVER` is `true` since
  2026-12-09 at the owner's request (missed, failed or interrupted days are caught up
  automatically, with the safeguards in docs/SCHEDULER_OPERATIONS.md section 5).
- This repository is public: never name the owner's private repositories in docs or commits.
