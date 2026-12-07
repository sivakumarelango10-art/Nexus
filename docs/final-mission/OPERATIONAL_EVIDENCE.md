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

**✅ Passed**, checked from the records at about 02:40 IST with `scripts/cycle_evidence.py`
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

**Not done yet.** Authorised by the owner only after criterion 23 passes, with warnings on
every channel, a 5-minute cancellable countdown and no forced closing (`SESSION_HANDOVER.md`,
step 2).

## Live integration checks

| Check | Result |
|---|---|
| Telegram and email TEST `8AB7EA` | arrived; confirmed by the owner (audit #569, #570), 2026-12-07 ~21:50 IST |
| Gmail app password rotation | **owner action outstanding** (`SECURITY_REPORT.md`) |
