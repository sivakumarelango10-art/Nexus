# Final mission progress log

A running log, so that any later session can pick up without guessing. No secrets go in here.
Times are IST (UTC+5:30) unless marked UTC.

## 2026-12-07 15:09: Phase 0, baseline

- `main` = `origin/main` = `63c7a2d`; working tree clean; nothing after `63c7a2d`.
- CI: run 47789207885 on `63c7a2d` succeeded (backend, dashboard).
- Acceptance: 45/49 verified. Open: 15 (owner approval), 23 (02:00 run), 24 (real reboot),
  30 (email/Telegram credentials).
- **New fact:** Windows restarted at 13:14 (clean restart, not caused by NEXUS or by a Claude
  session), between two working sessions. That gave real reboot evidence; see Phase 4.

## Phase 1: fleet

- 43 repositories: 38 fresh, 2 partial, 2 empty, 1 outdated (NEXUS itself, after the release
  commits). 0 failed, 0 inaccessible. Rescan jobs #98–#124: 27 succeeded, the last on 2026-12-07.
- Partial, with the exact check that was missing:
  - KalviLearn (scan #111, 67 %): `node-test` timed out at the 900 s step limit. The test script
    runs the app's multi-language code-execution pipeline in the network-less sandbox. Install,
    typecheck and security passed.
  - Typing-Agent (scan #119, 75 %): `python-deps` timed out at 900 s (PaddlePaddle, PaddleOCR,
    OpenCV, PySide6), so `pytest` was skipped as its prerequisite failed. Lint, security and
    pip-audit passed.

  Both limits are classified honestly and documented. No scanner change: raising the 900 s
  limit would slow every cycle, and the original repositories are not modified.
- Empty: both have 0 commits; GitHub answers 409 "Git Repository is empty" (checked live,
  read-only). They are empty, not inaccessible.
- Qraftly #1518 still `fixed`. Storeside: #1604 `fixed`, #1605/#1606 `fixed`, and their
  successors #3104/#3105 are low/probable `outside-tsconfig`. Theervu #1607 still open:
  recommendation A, remove the unused Prisma packages (no source imports `@prisma/client`, no
  script calls Prisma, 0 models). Proposal only.
- NEXUS self-rescan: scan #131 of `63c7a2d` (15:15–15:32), `partial` 71 %. That exposed scanner
  defect D-08 (below). The 9 high/critical secret-pattern results were inspected one by one:
  all are test fixtures of NEXUS's own secret scanner and redaction tests, left open for owner
  triage ([FLEET_FINDINGS](FLEET_FINDINGS.md), afternoon section).

## Phase 2: integrations

- Approval #3 (`create_repo`, `sivakumarelango10-art/mindvault-cli`, private): status
  `pending`, expires 2026-12-14 03:07 UTC, pin = the name only. The 9 rendered files were
  reviewed: 1,476 bytes, no secrets (gitleaks clean), no personal paths, no remotes, no scripts.
  Manifest SHA-256 `625f5930cd6f34e4492bcda5f992c5e882194967a660c12a65e15a3fa1e992b6`. **Not
  executed.**
- Email/Telegram: `nexus notify check`: channels on are dashboard and desktop; configuration
  OK. Neither email nor Telegram is configured, so **blocked on owner credentials**.

## Phase 3: scheduler

- Daily task: `Ready`, next run 2026-12-08 02:00; AC-only, stop on battery, wake to run.
  Read, not changed. The machine is on mains now.
- Preflight recorded in [operations/CYCLE_2026-12-08_REPORT.md](operations/CYCLE_2026-12-08_REPORT.md).
  The run itself is pending.

## Phase 4: reboot

- Real restart 13:14. 23 checks were run on the same boot; 22 pass, one does not.
  Details are in [operations/REAL_REBOOT_VERIFICATION.md](operations/REAL_REBOOT_VERIFICATION.md).
- Failed expectation: the sign-in health check ended with 0xC000013A and wrote no output. Root
  cause unknown (Task Scheduler history is off). Docker Desktop does not autostart (owner
  setting). NEXUS's `ensure_docker` started it in 14.7 s.
- Criterion 24 is **not verified**: it needs one more restart, now that the wrapper leaves a
  start/end trace.

## Defect register (this pass)

| ID | Subsystem | Severity | Description and root cause | Reproduction | Fix | Regression test | Needs owner? | Verification |
|---|---|---|---|---|---|---|---|---|
| D-01 | tests / observability | Medium | Tests wrote fake events into the live `data/logs/nexus.jsonl`. `cli.main` installs a root file handler at the default data dir, and it stayed for the whole session. | Run pytest, then compare the log size: +343 lines | conftest guard restores root handlers and fails if one points into `data/`; CLI test isolated | the guard (it failed the old test) | no | log size unchanged across a full run |
| D-02 | creator / approvals | Medium | `create_repo` approval pinned the name only; content rendered at execution could differ | change a template after approval, then execute | file manifest and `manifest_sha256` stored at request; checked before any GitHub write; hash audited | `test_approval_pins_the_starter_files_and_changed_content_is_refused` | approval #3 predates the pin | 0 GitHub writes on mismatch (test) |
| D-03 | notifications | Low | SMTP 5xx (refused sender, recipient or size) retried as temporary; no delivery receipt | fake SMTP raising `SMTPRecipientsRefused(550)` | 5xx permanent, 4xx temporary; `receipt` column | `test_smtp_failures_are_classified` (8 cases) | no | tests |
| D-04 | notifications | Low | A Telegram 200 without `ok`/`message_id` counted as sent | fake 200 `{"ok": true}` | requires `message_id`; receipt `telegram message_id N` | `test_telegram_failures_are_classified` (5 cases) | no | tests |
| D-05 | scheduler | Medium | The sign-in health check after the real restart ended 0xC000013A and left no trace | real restart 2026-12-07 13:14 | wrapper writes JSON `start`/`end` lines with the exit code | `test_wrapper_leaves_a_trace_when_windows_stops_the_run`, manual run in a scratch root | the next restart | **closed 2026-12-09**: sign-in run ended `"exit":0` |
| D-06 | docs / secrets | Low | SECURITY_AUDIT.md quoted the synthetic AWS-style key; gitleaks full history: 1 unreviewed hit | `gitleaks git .` | literal removed; old fingerprint reviewed in `.gitleaksignore` | `gitleaks git .`: no leaks | no | 15:27 scan clean |
| D-08 | scanner | High (wrong finding) | When the Python tool install failed, the test step still ran and "No module named pytest" became a high `test-failure` against the scanned repository (NEXUS scan #131, finding #3118). The test step depended only on the deps group. | scan with `python-tools` timing out | the test step `needs` the tools group; output showing the tool is missing makes the step "scanner tool unavailable" (not parsed, not covered); tools install limit 300 → 600 s | two tests in `test_scan_coverage.py` (both fail on the old code) | no | 431 passed; NEXUS rescan after the push |
| D-09 | fleet | Low | A scan of a newer head than the inventory's `last_commit_sha` (set by the last discovery) was shown as `outdated` | push, then scan without a discovery: NEXUS scan #132 | a completed scan records the head it cloned as the latest commit | `test_scan_of_a_newer_head_than_the_inventory_is_fresh_not_outdated` (fails on the old code) | no | test |
| D-10 | scheduler / logs | Medium | `cmd`'s `>>` holds its file with read-only sharing for the whole run (measured). While one scheduled command ran, every other write to `scheduler.log` failed: the wrapper's own lines were lost silently, and a sign-in health check during a cycle could not log at all | start a slow command, then append to `scheduler.log` from another process: "being used by another process" | each command's output has its own file; wrapper lines are written with `FileShare.ReadWrite` | `test_concurrent_run_of_the_same_command_is_skipped`, `test_console_cancel_is_recorded_and_the_run_still_finishes` (both lost their lines before) | no | real task run 16:56: start and end written |
| D-11 | health check | Medium | When the database could not be read, `nexus health-check` logged the error, printed all-zero counts and exited 0, the same as "healthy" | make a check raise `OperationalError` | readiness probe (3 tries, 5 s apart): `not_ready`, exit 5; a failed check: `check_failed` with the error, exit 5; never reported as corruption | `test_health_check_readiness.py` (7 tests) | no | tests; real task: `"status": "ok"` |
| D-12 | notifications | Medium | One delivery pass saved every result at the end: a stop mid-pass re-sent what it had already sent and didn't count the attempt, so a send that kept killing the process would repeat forever. A second pass at the same moment (API, worker, sign-in check) waited 5 s on the database lock, then gave up silently | `SimulatedCrash` during send; a second pass inside the first | claim (compare-and-set, attempt saved, 10-minute lease) → send outside the transaction → record; an interrupted claim retries after the lease and stops after 5 | `test_restart_during_delivery_retries_after_the_lease_and_counts_the_attempt` and `test_delivery_that_keeps_being_interrupted_stops` (both fail on the old code); `test_two_delivery_passes_at_once_send_each_message_once` (passes on both: the old code didn't double-send in it, it stalled) | no | 55 notification tests |
| D-13 | scheduler | Medium | The wrapper had no time bound, no guard against two runs of one command, no record of a console event, and no report of an earlier run that never finished (the 0xC000013A case) | real restart 2026-12-07 | `signal` line from a console handler; command in its own hidden console; timeout 124; per-folder lock (exit 3); `previous_run_unfinished`; exit 125 for a bad setup | `tests/unit/test_task_wrapper.py` (10 tests, real PowerShell) | the next restart | open until a restart passes |
| D-14 | triage | Low → **fixed 2026-12-07 19:30 IST** | A finding's fingerprint was tool + rule + file + message, and secret messages never include the value, so a false-positive decision covered every later hit of that rule in that file. #3110/#3112 and #3113–#3115 shared fingerprints | read `findings.py` and the database; regression test on the old code: the second, real token in a triaged file came out `false_positive` | secret findings carry a keyed digest of the matched value (HMAC-SHA256, 64 bits, key `data/secret-fingerprint.key`, created once, never the value) in the fingerprint. Migration: rows stored before keep their id, fingerprint and status; a new row of the same issue inherits *first seen* but never a dismissal (it gets the evidence note "triage this value on its own"); an old open row is not called fixed while the issue persists | `tests/unit/test_secret_fingerprint_scope.py` (5 tests; the end-to-end one fails on the old code) | no | NEXUS scan #134 + live check below |
| D-15 | scheduler | Low → **fixed 2026-12-09** | The 10:00 IST hourly health check on 2026-12-09, which started the catch-up cycle, lost its `end` line; the 11:00 run reported `previous_run_unfinished`. Not a hang: the Windows PowerShell log shows the wrapper stopped normally at 10:01:04 (event 403). Root cause: the catch-up's output handle came from Python's `open("ab")`, whose append is emulated inside the opening process only; the child inherited a handle that wrote at the file's old end, so its output overwrote the `end` line appended a moment later | real processes: open the log `"ab"`, start a child that writes after 1.5 s, append a line meanwhile: the line is overwritten | the catch-up writes to its own `scheduler-recovery.log`, opened with FILE_APPEND_DATA only (O_APPEND elsewhere), so every write lands at the end | `test_a_childs_output_never_overwrites_lines_appended_after_it_started` (fails with a plain `"ab"` handle) | no | test with real processes; the next real catch-up will show both lines |
| D-07 | acceptance docs | Low | Matrix row 41 still said 411 tests; row 47 named an older commit | read the matrix | updated | n/a | no | this pass |

### D-14 live verification (2026-12-07, NEXUS scan #134)

- Backup `nexus-20261207-130228.db` taken before the rescan.
- Scan #134 (head `6a34b97`): succeeded, coverage 100 %. The same 8 secret locations as #3109–#3116, now
  #3173–#3180, each with its own fingerprint; *first seen* carried from the older rows.
- Each of the 8 lines was read again: all are synthetic inputs of NEXUS's own unit tests
  (placeholder hosts, an alphabet-sequence key id, a PEM header without key material). Each was
  triaged `false_positive` separately with a reason naming the test and "this value only";
  every triage changed **exactly 1 row**. NEXUS health 55 → 100.
- Live check with the real key and the real triage table: a new secret-shaped value appended to
  the already-triaged `tests/unit/test_memory.py` gets a new fingerprint that is **not**
  suppressed; under the old fingerprint it **would** have been hidden.
- Older rows (34 open rows of scans before #134) were left as they are: history is not rewritten.

Not defects (checked):
- "idea skipped: invalid repository name 'apiwatchdog'" in the pre-fix scheduler log was an
  artefact of decoding the old mixed UTF-16/UTF-8 file.
- Docker down after the restart: Docker Desktop's own autostart is off by the owner's choice.

## Tests and gates in this pass

| Gate | Result |
|---|---|
| ruff | clean |
| pyright | 0 errors |
| pytest (default) | **431 passed**, 5 deselected (afternoon); **452 passed** after the evening pass |
| pytest -m docker | 4 passed (real sandbox) |
| pytest -m live | 1 passed (read-only GitHub) |
| gitleaks (history and working tree) | no unreviewed leaks |
| pip-audit (runtime deps) | no known vulnerabilities |
| npm audit (dashboard, prod and all) | 0 vulnerabilities |

## 2026-12-07 15:46: after the fix commit

- `9915363` pushed; CI run 47797485024: backend ✅, dashboard ✅.
- Receipt column applied to the live database through the normal additive path
  (`nexus doctor --no-probe`); audit chain OK, 543 entries.
- NEXUS scan #132 of `9915363`: succeeded, 100 %, high confidence; #3118 `fixed`.
  First live dependency-cache hits: python-tools 50.9 s (was a 300 s timeout), dashboard
  npm install 44.8 s (was 409.6 s).
- D-09 found and fixed (next commit).

## 2026-12-07 16:18: criterion 15 closed

- `cc82148` pushed; CI run 47799071718: backend ✅, dashboard ✅ (10:21 UTC).
- Owner in chat: "Yes, approve #3". Before approving, everything was checked again: status
  pending, expiry 2026-12-14 03:07 UTC, the rendered content's manifest still
  `625f5930…e992b6`, and the name still free (GitHub 404).
- `nexus approvals approve 3` (reason quotes the owner) → job #125 → `nexus worker`:
  1 succeeded. GitHub, read-only: private, `main`, commits `692a856` (auto-init) and `4b7db3c`;
  exactly the 9 approved files, each SHA-256 equal to the manifest. Audit #546–#550; chain OK
  (551). Idea #1 → `created`.
- Acceptance: **46/49**.

## 2026-12-07 16:20–17:30: evening pass (operational reliability)

- Reboot health check investigated without a restart (REAL_REBOOT_VERIFICATION,
  "Investigation"). The Windows logs show the engine started at 13:15:21 and never stopped
  normally. A Task Scheduler stop was ruled out: it gives 0x41306, measured with two temporary
  tasks that were then deleted. So was the task's setup: the same task run on demand gives 0x0.
  The event that ended it is not in the available logs, so no cause is named. D-10, D-11 and
  D-13 fixed so that the next restart records it.
- Notification delivery made claim/send/record (D-12). Receipts are shown on the dashboard.
- 02:00 readiness re-checked: on AC, task settings unchanged, doctor OK (CYCLE_2026-12-08_REPORT).
- Fleet: partial scans investigated (no safe improvement); triage commands prepared; D-14 found.
- Gates: ruff clean; pyright 0; pytest 452 passed; `-m docker` 4 passed; `-m live` 1 passed;
  dashboard lint (0 warnings), typecheck, 18 unit tests, Playwright 48 passed (production build
  into `.next-e2e`); pip-audit 0; npm audit 0 (prod and all); bandit 0 High, the same 4 reviewed
  Medium; gitleaks history and `data/logs` clean; zizmor 0. The real `nexus.jsonl` and
  `scheduler.log` grew by 0 bytes during the full test run.
- Acceptance unchanged: **46/49** (23, 24 and 30 still need real events or the owner).

## 2026-12-07 18:25–19:30: final completion pass

- Baseline 18:25 IST: `main` = `origin/main` = `6a34b97`, CI green, doctor WARN only for the old
  task result and the 2 partial repositories, queue empty, audit chain OK.
- **D-14 fixed** (`1c0c513`; CI fix `ca2d170`, green): per-value secret fingerprints, migration
  that keeps history but never an old blanket dismissal. NEXUS scan #134, 8 fixture findings
  triaged one by one (1 row each), live check that a new secret in a triaged file stays open.
- **`nexus notify setup`** added (`1c0c513`): terminal-only, secrets typed hidden into Credential
  Manager, TEST message, arrival confirmation recorded in the audit log. Launched for the owner
  at 18:58; not completed (no secret stored, no `.env` setting): criterion 30 still blocked.
- **Restart evidence collector** (`ac610a8`): installed, tested in all four modes. Not armed:
  it is armed just before the controlled restart, which waits for the 02:00 verification.
- **Typing-Agent**: measured. `evdev` (via `pynput`) cannot build in the sandbox image; a cache
  would only shorten the failure (824 s cold, 21 s warm). No cache added; coverage stays 75 %
  (`37a0ef0`, FLEET_FINDINGS "Final pass").
- **Theervu AI #1607**: Prisma re-verified unused on `2d2b833`; branch
  `nexus/fix/remove-unused-prisma` prepared; lockfile regenerated (strict subset: 350 packages
  removed, none added, no integrity change). Sandbox, `main` vs branch: install OK, `tsc` OK,
  vitest 181/181 on both; offline `next build` fails identically on both (Google Fonts
  download). Build with network: in progress.
- Security: `gitleaks` full history (71 commits), `data/logs`, `data/evidence`: no leaks.
  Restore drill on `nexus-20261207-130228.db`: integrity ok, audit chain ok, 4,436 rows.
- Performance: 12 API endpoints, best of 3, 3–66 ms. `-m live` 1 passed. Dashboard lint,
  typecheck, 18 unit tests pass.

## Still open after this pass

| What | Why blocked | Exact operation | Risk | Expected result | How to authorize |
|---|---|---|---|---|---|
| ~~Criterion 15~~ | done 2026-12-07 10:48 UTC | | | | |
| Criterion 23 | real-world event | Task Scheduler starts the cycle at 02:00 on 2026-12-08 | none | `cycle_runs` row with trigger `scheduled`, slot 2026-12-08, on time, succeeded | keep the laptop plugged in and signed in at 02:00 |
| ~~Criterion 24~~ | passed 2026-12-09: sign-in 09:33 IST, health check `end` `"exit":0` (REAL_REBOOT_VERIFICATION, retest) | | | | |
| ~~Criterion 30~~ | done 2026-12-07 ~22:00 IST: TEST `8AB7EA` arrived on Telegram and by email, confirmed by the owner (audit #569, #570) | | | | |
| (was) Criterion 30 | credentials | store the SMTP password / bot token with `nexus keys`, set the `.env` names, then `nexus notify check` and `nexus notify test --severity ERROR` | a real email and Telegram message are sent | receipts recorded and messages seen | the owner configures and runs the test (NOTIFICATIONS §3–4) |
| Tag `0.1.0` | owner decision | `git tag -a 0.1.0 <final SHA>` and push the tag | public release marker | tag on the CI-green final commit | say "create the 0.1.0 tag" |
