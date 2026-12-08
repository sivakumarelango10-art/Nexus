# Acceptance matrix

Every requirement of the completion mission, with its status and evidence. Checked on
2026-12-07 (updated 16:25 IST: approval #3 executed; earlier a real Windows restart; see [FINAL_MISSION_PROGRESS](FINAL_MISSION_PROGRESS.md)). The workflow-level detail (A–Q) is in [TESTING_AND_QA §3](TESTING_AND_QA.md), and the
earlier stage-by-stage record is in [IMPLEMENTATION_TRACKER](IMPLEMENTATION_TRACKER.md).

| Status | Meaning |
|---|---|
| ✅ real | Works and was observed working on this PC against the real service (GitHub, Docker, Ollama, cloud AI, Windows) |
| ✅ tested | Implemented and covered by automated tests with fakes. Not yet observed against the real service. |
| 🟡 partial | Part of it is verified; the rest is stated |
| 🔒 blocked | Implemented, but verification needs something only the owner can give (a credential, a decision, a night on mains power) |
| ⏳ running / pending | Verification is under way, or waits for a scheduled time that has not come yet |
| ❌ failed | Tried for real and one of its own acceptance checks did not pass |

"Implementation" and "operational verification" are scored separately in the
[FINAL_COMPLETION_REPORT](FINAL_COMPLETION_REPORT.md).

## 1. Platform capabilities

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | Discover every owned repository with metadata and access state | ✅ real | 43 repositories; `pytest -m live`; drill: 43 stored once (TESTING_AND_QA, Workflow A) |
| 2 | Scan untrusted code only in a hardened sandbox, with honest coverage | ✅ real | [DOCKER_SANDBOX](DOCKER_SANDBOX.md); `test_scan_coverage.py`; fleet rescans |
| 3 | AI diagnosis with evidence | ✅ real | agent review goals 1–7 ([FLEET_FINDINGS](FLEET_FINDINGS.md)) |
| 4 | Repair: patch verified in the sandbox before anything is published | ✅ real (fixture) | repairs #1, #2 |
| 5 | Approval workflow pinned to the diff / head SHA / repository name, checked again before writing | ✅ real (fixture) | approvals #1 (`open_pr`) and #2 (`merge`) |
| 6 | Publishing and merging | ✅ real (fixture) | fixture PRs #1 and #2. Real repositories other than the fixture: proposals only, by policy. |
| 7 | Approval pipeline under failure (10 scenarios) | ✅ tested | `test_approval_failures.py` |
| 8 | Autonomy modes 1–5, kill switch, audit history | ✅ real | dashboard and CLI; e2e; `nexus audit-log`, `nexus audit-verify` |
| 9 | Multi-agent orchestration (P1): 10 roles, leases, locks, retries, recovery | ✅ real | 8 goals succeeded, including 4 reviews at once and lease recovery after Modern Standby ([AGENT_SYSTEM](AGENT_SYSTEM.md)) |
| 10 | Long-term memory (P2): ranked recall, provenance, dedupe, corrections, secret refusal | ✅ real | 16 entries embedded with `nomic-embed-text`; 5 recalled by later goals ([MEMORY_SYSTEM](MEMORY_SYSTEM.md)) |
| 11 | Hybrid AI: local first for private code, cloud fallback for public, no quota evasion | ✅ real | Workflow L: Ollama down → Groq for public, clean failure for private ([AI_PROVIDER_ROUTING §4](AI_PROVIDER_ROUTING.md)) |
| 12 | AI circuit breaker and 429 back-off | ✅ tested | `test_ai_router.py` |
| 13 | Quota scope `provider` kept; no key rotation to get around limits | ✅ real | setting unchanged; `test_429_never_rotates_to_another_project_or_account_by_default` |
| 14 | Project creator: templates install, build and test | ✅ real (sandbox) | `pytest -m docker`: 4 passed; a broken Node test script found and fixed |
| 15 | Project creator: create a real repository | ✅ real | approval #3 approved by the owner in chat and executed 2026-12-07 10:48 UTC (job #125): private `mindvault-cli` created, commit `4b7db3c` with exactly the 9 approved files, every SHA-256 equal to the approved manifest `625f5930…e992b6`; audit #546–#550 ([FINAL_COMPLETION_REPORT §F](FINAL_COMPLETION_REPORT.md)) |
| 16 | Shared dependency cache, size cap enforced | ✅ real + ✅ tested | live hit 12.1 s → 5.4 s; first hits in the live database 2026-12-07 (NEXUS scan #132: npm install 409.6 s → 44.8 s, Python tools timeout → 50.9 s); cap after every cycle (`test_unattended_cycle.py`) |
| 17 | 3D command centre shows real backend state live | ✅ real API, seeded data | Workflow O e2e test; gate 10 ([3D_COMMAND_CENTRE §4](3D_COMMAND_CENTRE.md)) |
| 18 | UI gates: zero console errors, CLS 0, WebGL loss recovery, reduced motion, axe | ✅ real (Chromium) | `npm run e2e`; result in [TESTING_AND_QA §2](TESTING_AND_QA.md) |
| 19 | Frame-time budget on the target GPU | ✅ real | gate 7: p95 16.80 ms at tier medium on this PC, 2026-12-07 |
| 20 | Fleet scan state and refresh | ✅ real | rescan jobs #98–#124: 27 succeeded, 0 failed, 0 retried; fleet 38 fresh, 2 partial, 2 empty, 1 outdated (NEXUS, new commits); Qraftly and Storeside verdicts confirmed on unchanged commits ([FLEET_FINDINGS](FLEET_FINDINGS.md)) |
| 21 | Hybrid deployment: local installation + secret-free cloud job | ✅ real | `public-snapshot` scheduled run succeeded on 2026-12-07; CI green ([DEPLOYMENT](DEPLOYMENT.md)) |

## 2. Operations

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 22 | Daily cycle runs unattended from Task Scheduler | ✅ real (catch-up) | cycle #1, 2026-12-07, with backup, plan and worker ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)) |
| 22a | Scheduled tasks start even while the API holds `nexus.exe` | ✅ real | wrapper uses `--no-sync`; run by hand with the exe held: exit 0; `test_windows_scripts.py` |
| 23 | An on-time 02:00 run | ✅ real | the Windows task started the cycle by itself at **02:00:01 IST on 2026-12-08** (LastTaskResult 0, wrapper end marker exit 0); cycle #2, trigger `scheduled`, slot 2026-12-08, one row only, succeeded at 02:07:54; new backup, 8/8 jobs, 0 failed, audit chain OK (592); task settings unchanged: [operations/CYCLE_2026-12-08_REPORT](operations/CYCLE_2026-12-08_REPORT.md). Not simulated, no manual run. |
| 24 | Reboot / sign-out survival | ❌ failed (1 check); fix applied, retest needs a sign-in | **controlled restart 2026-12-08 02:18** (graceful, warned on 3 channels, no `/f`): API and dashboard 200, audit chain OK and unchanged (592), no new job, scan, PR, merge or publish, queue idle, task settings unchanged, collector completed. **But** the sign-in health check again ended 0xC000013A: the wrapper recorded a console `close` event 19 s after start. **Cause confirmed:** Windows hands the task's console to Windows Terminal, which shows a closable window. **Fix applied 09:25 IST** (owner approved): the task starts through `scripts/windows/run_hidden.vbs` (hidden, exit code passed through); verified on demand, result 0, no Terminal window. A restart or sign-out/sign-in must still show result 0. First restart 2026-12-07 13:14 failed the same check. [operations/REAL_REBOOT_VERIFICATION](operations/REAL_REBOOT_VERIFICATION.md) |
| 25 | Missed and interrupted cycles detected, never reported as success | ✅ real | Workflow Q drill; `test_unattended_cycle.py` |
| 26 | Docker down → scans postponed, one alert | ✅ real + ✅ tested | found by cycle #1; `JobQueue.defer` tests |
| 27 | Backups every cycle, verified restore | ✅ real | `nexus backup --verify-restore`; restore into a separate folder ([BACKUP_AND_RECOVERY §3](BACKUP_AND_RECOVERY.md)) |
| 28 | Recovery after interruption: no duplicate or destructive action | ✅ real (scratch data) | Workflow Q: 3 jobs, 43 distinct repositories, audit chain OK; defect found and fixed (`b168659`). Restart drill: replayed publish/merge of both merged repairs refused with 0 GitHub calls |
| 29 | Notifications: dashboard and desktop | ✅ real | 39 desktop deliveries, 0 failed ([NOTIFICATIONS](NOTIFICATIONS.md)) |
| 29a | Notification events: failed scans and repairs, approvals, PRs opened, merges, scheduler, backup and provider failures, cycle summaries | ✅ tested | `test_repair.py` (repair, PR, merge events), `test_notifications.py`, `test_unattended_cycle.py` |
| 30 | Notifications: email and Telegram | ✅ real | **configured and live-tested 2026-12-07 ~21:50 IST**: TEST `8AB7EA` (notification #45) — Telegram Bot API `message_id 4`; Gmail SMTP accepted the message; desktop shown. Diagnosis and fixes in [NOTIFICATIONS §1](NOTIFICATIONS.md). Both arrived: confirmed by the owner, audit #569 and #570. Earlier: code tested with fakes, including 14 failure classes and interrupted/overlapping deliveries (D-12). |
| 31 | Observability: one health report | ✅ real | `nexus doctor`, `/api/diagnostics`, Platform health panel |
| 32 | Audit log: hash-chained and readable | ✅ real | `nexus audit-verify` OK; `nexus audit-log` |

## 3. Security

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 33 | Dependency vulnerability scans | ✅ real | pip-audit 0, npm audit 0 ([SECURITY_AUDIT](SECURITY_AUDIT.md)) |
| 34 | Static analysis | ✅ real | bandit: 0 high; mediums reviewed |
| 35 | Secrets never committed | ✅ real | gitleaks over the full history (2026-12-07 15:27: no unreviewed leaks); 4 reviewed fingerprints in `.gitleaksignore` |
| 36 | CI supply chain | ✅ real | zizmor; actions pinned to SHAs; no persisted token |
| 37 | Repository content cannot change policy or run code outside the sandbox | ✅ tested | `.nexus/` planted-directory fix; `python -I` |
| 38 | Writes only where allowed; merges into real repositories need approval | ✅ real + ✅ tested | `NEXUS_WRITE_ALLOWLIST` empty; writer re-checks approvals |
| 39 | Loopback-only API, CSRF / DNS-rebinding guards | ✅ tested | `150f1cd`; e2e cross-origin refusal |

## 4. Quality gates

| # | Gate | Status | Result |
|---|---|---|---|
| 40 | ruff, pyright | ✅ | clean |
| 41 | pytest (unit + integration) | ✅ | 452 passed, 5 deselected (marker tests, below); 2026-12-07 evening |
| 42 | pytest -m docker | ✅ | 4 passed (re-run 2026-12-07 afternoon) |
| 43 | pytest -m live | ✅ | 1 passed (read-only GitHub calls) |
| 44 | ESLint, tsc, vitest, production build | ✅ | clean; 18 passed |
| 45 | Playwright UI gates | ✅ | 48 passed, including the frame-time gate |
| 46 | Database: additive schema check, audit chain, restore drill | ✅ | `audit-verify` OK; restore drill OK |
| 47 | CI on the release commit | ✅ | `c35e3a5`: backend and dashboard jobs green |

No test was skipped, weakened or deselected to reach these results. The `live` and `docker`
markers are not run by a plain `pytest` because they need the owner's GitHub login and Docker;
they were run separately and passed.

## 5. Documentation

All 25 required documents exist:
[README](../README.md), [ARCHITECTURE](ARCHITECTURE.md), [INSTALLATION](INSTALLATION.md),
[CONFIGURATION](CONFIGURATION.md), [USER_GUIDE](USER_GUIDE.md), [ADMIN_GUIDE](ADMIN_GUIDE.md),
[AGENT_SYSTEM](AGENT_SYSTEM.md), [MEMORY_SYSTEM](MEMORY_SYSTEM.md),
[AI_PROVIDER_ROUTING](AI_PROVIDER_ROUTING.md), [AUTONOMOUS_REPAIR](AUTONOMOUS_REPAIR.md),
[APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md), [DOCKER_SANDBOX](DOCKER_SANDBOX.md),
[SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md), [BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md),
[NOTIFICATIONS](NOTIFICATIONS.md), [PROJECT_CREATOR](PROJECT_CREATOR.md),
[3D_COMMAND_CENTRE](3D_COMMAND_CENTRE.md), [API_REFERENCE](API_REFERENCE.md),
[TROUBLESHOOTING](TROUBLESHOOTING.md), [TESTING_AND_QA](TESTING_AND_QA.md),
[DEPLOYMENT](DEPLOYMENT.md), [RELEASE_NOTES](RELEASE_NOTES.md),
[FLEET_FINDINGS](FLEET_FINDINGS.md), [SECURITY_AUDIT](SECURITY_AUDIT.md) and this page.
