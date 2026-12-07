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

**Not run yet.** To be filled in from the records after the run (`SESSION_HANDOVER.md`,
step 1, and `docs/operations/CYCLE_2026-12-08_REPORT.md`).

## Criterion 24: controlled restart

**Not done yet.** Authorised by the owner only after criterion 23 passes, with warnings on
every channel, a 5-minute cancellable countdown and no forced closing (`SESSION_HANDOVER.md`,
step 2).

## Live integration checks

| Check | Result |
|---|---|
| Telegram and email TEST `8AB7EA` | arrived; confirmed by the owner (audit #569, #570), 2026-12-07 ~21:50 IST |
| Gmail app password rotation | **owner action outstanding** (`SECURITY_REPORT.md`) |
