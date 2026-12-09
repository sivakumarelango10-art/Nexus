# Operational evidence (final mission)

Real events on the owner's machine only. Simulations and test fixtures are reported elsewhere
(`FUNCTIONAL_TEST_REPORT.md`) and never counted here.

## Baseline (2026-12-07, 22:07 IST)

See `BASELINE.md`: 47 / 49 criteria verified, audit chain 571 entries valid, fleet 40 fresh /
1 partial / 2 empty, daily-cycle task Ready for 2026-12-08 02:00 with AC-only, stop on battery
and wake unchanged, API and dashboard answering.

## Checks before the 02:00 slot (2026-12-07, 23:2x IST, read-only)

| Check | Result | Source |
|---|---|---|
| Task `\NEXUS AI daily cycle` | Ready; next run 2026-12-08 02:00 IST; AC-only true, stop on battery true, wake true, IgnoreNew, PT6H; trigger boundary 2026-12-06 02:00 | `scripts/cycle_evidence.py` |
| `cycle_runs` | 1 row (slot 2026-12-07, catch-up at 08:34 IST, succeeded); no row yet for 2026-12-08 | same |
| Test isolation | All of tonight's test runs used the fixture API on :8799 and temporary databases; the owner's database, API and dashboard were not touched, and no real notification was sent | `FUNCTIONAL_TEST_REPORT.md` |

## Criterion 23: scheduled cycle, slot 2026-12-08 02:00 IST

**✅ Passed**, checked from the records at about 02:10 IST with `scripts/cycle_evidence.py`
(read-only), `nexus audit-verify` and `nexus doctor`. Full table:
`docs/operations/CYCLE_2026-12-08_REPORT.md`.

| Check | Result |
|---|---|
| On time | task LastRunTime 2026-12-08 02:00:01 IST, missed 0; cycle row started 02:00:03.9 IST |
| Result | LastTaskResult 0; wrapper end marker exit 0 after 472 s; log `{"cycle_exit": 0}` |
| One row | cycle #2, trigger `scheduled`, slot `2026-12-08`, status `succeeded`; one row for the slot |
| Work | backup `nexus-20261207-203003.db` (2.3 MB); 8 jobs succeeded, 0 failed; 5 scans (3 succeeded, 2 empty); 1 repair goal succeeded; queue empty afterwards |
| Notifications | `cycle_started` and `cycle_completed` recorded in the dashboard; no external send, because the owner's routing starts at WARNING (desktop) and ERROR (email, Telegram) |
| Audit | chain OK, 592 entries |
| Services | API 200, dashboard 200 |
| Task settings | unchanged: AC-only, stop on battery, wake, IgnoreNew, PT6H, daily 02:00 |

## Criterion 24: controlled restart

**✅ Passed 2026-12-09** (retest below). First, the controlled restart at 02:18:05 IST on 2026-12-08, after criterion 23 passed, failed one check:
- **Restart:** warning #48 was delivered to desktop, email and Telegram, then a 5-minute
  cancellable countdown ran. The restart used `shutdown /r /t 0` without `/f`, and Windows
  recorded a clean shutdown.
- **Collector:** completed at 09:17:47. The evidence is in
  `data/evidence/restart-20261208-091747/evidence.json`, which is local and not in Git.
- **Passed:** the API and dashboard returned 200. The audit chain was OK and unchanged at 592
  entries. No job, scan, PR, merge or publish happened after the restart. The queue was idle,
  and both tasks' settings were unchanged.
- **Failed:** the sign-in health check. The 07:56 run was cut off by the owner's Start-menu
  shutdown. The 09:03 run got a console `close` event at 09:04:07 and ended 0xC000013A with no
  end line.
- **Cause:** confirmed at 09:22. The task's console is handed to Windows Terminal, whose
  window can be closed.
- **Fix:** applied at 09:25 with the owner's approval. The health-check task starts through
  `scripts/windows/run_hidden.vbs`. An on-demand run at 09:26 gave result 0 and opened no Terminal
  window.
- **Retest (2026-12-09), passed:** the owner shut the PC down from the Start menu at 00:19 IST
  (Fast Startup) and signed in at 09:33:13 (new session 3). The health check started at
  09:33:27, hidden, and ended at 09:34:42 with `"exit":0` after 74.9 s, with no console event and
  output `"status": "ok"`. Doctor had no FAIL, the audit chain was OK (615 entries), the API and
  dashboard returned 200, and there was no duplicate job or cycle row
  (`docs/operations/REAL_REBOOT_VERIFICATION.md`, retest).

## Live integration checks

| Check | Result |
|---|---|
| Telegram and email TEST `8AB7EA` | arrived; confirmed by the owner (audit #569, #570), 2026-12-07 ~21:50 IST |
| Gmail app password rotation | **owner action outstanding** (`SECURITY_REPORT.md`) |
