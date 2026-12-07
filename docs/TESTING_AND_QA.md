# Testing and QA

How NEXUS is verified, how to verify a release, and the status of every acceptance workflow.
The test layers and UI gates are defined in [TESTING_STRATEGY](TESTING_STRATEGY.md). The older
step-by-step mapping of specification workflows A–I to tests is in
[QA_WORKFLOWS](QA_WORKFLOWS.md).

## 1. Verify a release

Run from `F:\Nexus`. Every command must pass on the release commit.

| Gate | Command | Notes |
|---|---|---|
| Backend lint | `uv run ruff check backend tests scripts` | |
| Backend types | `uv run pyright` | strict on `backend/nexus` |
| Backend tests | `uv run pytest` | unit + integration; GitHub, AI and SMTP are faked |
| Sandbox tests | `uv run pytest -m docker` | needs Docker; builds and tests every project template in the real sandbox |
| Live GitHub | `uv run pytest -m live` | read-only calls to the owner's account |
| Dashboard lint / types / unit | `cd apps\dashboard; npm run lint; npm run typecheck; npm test` | |
| Production build | `npm run build` | |
| UI release gates | `npm run e2e` | builds into `.next-e2e`, starts its own API (8799) and web server (3100) with seeded data |
| Frame time | `npm run e2e:perf` | on the target GPU only |
| Security | see [SECURITY_AUDIT](SECURITY_AUDIT.md) | pip-audit, npm audit, bandit, zizmor, gitleaks |
| Database | `uv run nexus audit-verify`, `uv run nexus backup --verify-restore` | |
| CI | GitHub Actions `ci` on the release commit | lint, types, tests, build; no e2e or Docker tests in CI |

If a test needs credentials or a service that isn't available, it is reported as **blocked** with
the reason, never skipped silently. While a scan worker holds `.venv\Scripts\nexus.exe`, use
`uv run --no-sync …` (and `UV_NO_SYNC=1` for `npm run e2e`) so `uv` doesn't try to reinstall it.

## 2. Results on 2026-12-07

| Suite | Result |
|---|---|
| ruff, pyright | clean |
| pytest | **452 passed**, 5 deselected (1 live, 4 docker); 2026-12-07 17:15 IST. `-m docker`: 4 passed; `-m live`: 1 passed. Includes `test_task_wrapper.py` (10 tests that run the real scheduled-task script on Windows; skipped on Linux CI) |
| pytest -m docker | **4 passed** |
| pytest -m live | **1 passed** (read-only calls to the owner's GitHub account) |
| ESLint, tsc | clean |
| vitest | **18 passed** |
| Playwright (`npm run e2e`) | **48 passed**: 46 chromium (gates 1–4, 6, 8–10, Workflow O and the control round-trips), 1 no-webgl (gate 5), 1 perf (gate 7: p95 frame time 16.80 ms at tier medium on this PC) |
| Production build | `next build` into `.next-e2e` as part of `npm run e2e`: passed |
| CI | green on every pushed commit, including the release commit `c35e3a5` |

## 3. Acceptance workflows A–Q

"Real" means the owner's GitHub account, Docker, Ollama and cloud AI on this PC. "Simulated" means
the in-memory GitHub and fake providers in the test suite.

| | Workflow | Status | Evidence |
|---|---|---|---|
| A | Repository discovery | **verified (real)** | `nexus discover`: 43 repositories with metadata and access status; `pytest -m live`; drill on 2026-12-07: 43 stored once, 291 API calls |
| B | Repository scanning | **verified (real)** | Sandbox scans of the fixture and the fleet rescan (section 4); coverage, partial and failure states in `test_scan_coverage.py` |
| C | AI diagnosis | **verified (real)** | Agent review goals 1–7 (fixture, Qraftly, Theervu AI, Storeside) produced evidence-based diagnoses ([FLEET_FINDINGS](FLEET_FINDINGS.md)) |
| D | Repair | **verified (real, fixture)** | Repairs #1 and #2: patch applied to a copy and verified in Docker before publishing |
| E | Approval | **verified (real, fixture)** | Approval #1 (`open_pr`) and #2 (`merge`, pinned to the verified head) decided in the dashboard and executed |
| F | Publishing | **verified (real, fixture)** | Fixture PRs #1 and #2 opened by NEXUS on GitHub |
| G | Merge | **verified (real, fixture)** | PR #1 merged by the merge gate; PR #2 merged after a separate merge approval |
| H | Memory | **verified (real)** | 16 entries (architecture, bug, execution, policy), all embedded with `nomic-embed-text`. 5 were recalled and used by later agent tasks on 2026-12-06 (`use_count` 1, Qraftly and Theervu AI goals). Use in replanning is covered by `test_agents.py`. |
| I | Multi-agent | **verified (real)** | 8 goals succeeded (7 reviews, 1 repair), including 4 reviews started together; lease recovery after a real Modern Standby (goal 2) |
| J | Fleet refresh | **verified (real)** | 27 rescan jobs, all succeeded on the first attempt (25 complete, 2 partial); fleet 38 fresh of 43; section 4 |
| K | Project creation | **verified (real)** | All 3 templates install, build and pass their tests in the sandbox (`pytest -m docker`, found and fixed a broken Node test script). Approval #3, approved by the owner, created the private `mindvault-cli` on 2026-12-07 10:48 UTC: 9 files, each SHA-256 equal to the approved manifest, audit #546–#550 ([FINAL_COMPLETION_REPORT §F](FINAL_COMPLETION_REPORT.md)). |
| L | Hybrid AI | **verified (real)** | Local `qwen3:4b` 86.9 s; Groq 899 ms; Ollama made unreachable → public request fell back to Groq in 1,198 ms, private request failed cleanly ([AI_PROVIDER_ROUTING §4](AI_PROVIDER_ROUTING.md)) |
| M | Scheduler | **verified (real), with one caveat** | Cycle #1 (`scheduled`, slot 2026-12-07) ran with backup, plan and worker, and its durable record is in `cycle_runs`. It ran as the catch-up after the 02:00 slot was skipped **on battery**, as designed. A clean on-time 02:00 run is still to be observed: the next slot is 2026-12-08 02:00, after this record was written, so it is **pending**, not verified. |
| N | Backup and restore | **verified (real)** | Backup, restore drill, and NEXUS started against a restored copy in a separate folder ([BACKUP_AND_RECOVERY §3](BACKUP_AND_RECOVERY.md)) |
| O | 3D command centre | **verified (real API, seeded data)** | E2E: stop and resume through the API while the page only watches; the avatar follows over SSE with no navigation. Gate 10: avatar state equals the backend's job state. |
| P | Notifications | **desktop verified (real); email and Telegram blocked** | 39 real desktop deliveries, 0 failed. Email and Telegram are not configured: `nexus notify check` on 2026-12-07 found no settings and no stored secrets. Live sends are blocked on owner credentials; failure handling and duplicate prevention are tested with fakes ([NOTIFICATIONS §1](NOTIFICATIONS.md)) |
| Q | Recovery | **verified (real, scratch data)**; real reboot: **one check failed** | Drill below, and a simulated restart drill on a copy of the live database ([SCHEDULER_OPERATIONS §6a](SCHEDULER_OPERATIONS.md)). A real restart on 2026-12-07 13:14, with NEXUS idle: data, services, policy and audit chain intact, but the sign-in health check ended 0xC000013A without output ([operations/REAL_REBOOT_VERIFICATION](operations/REAL_REBOOT_VERIFICATION.md)). |

### Workflow Q drill (2026-12-07)

Run against a separate data folder (`NEXUS_DATA_DIR` in the scratchpad), with scans, project
creation and notification channels off. The live database was not touched.

1. Started `nexus cycle`. After 2 s, the discover job was running.
2. Killed the whole process tree (`taskkill /F /T`). The cycle row and the job were left `running`.
3. `nexus health-check`:
   - marked cycle #1 `interrupted` ("the cycle process ended without finishing …"), never
     `succeeded`;
   - raised an ERROR `cycle_interrupted` alert and released the lock;
   - did **not** rerun anything (auto-recovery off).
4. The job's 1-hour lease was moved into the past in the scratch DB, standing in for the hour
   passing.
5. `nexus cycle` again:
   - succeeded (exit 0);
   - the interrupted discover job was re-queued and completed on attempt 2;
   - **no duplicate job** (3 jobs in total) and no duplicate repositories (43 rows, 43 distinct).
6. `nexus audit-verify`: chain OK.
7. **Defect found:** the interrupted run's `discovery_runs` row stayed `running`. Fixed in
   `b168659` (interruption recorded in-process, plus a health-check sweep after 3 hours). After
   the fix, the stuck row was closed as `interrupted` with the chain still intact. Its start time
   was aged in the scratch DB to pass the 3-hour threshold.

## 4. Fleet rescan (Workflow J)

Completed 2026-12-07 06:27 UTC. Per-repository results (scan, commit, coverage, confidence, health, findings) and the Qraftly and Storeside verifications: [FLEET_FINDINGS](FLEET_FINDINGS.md).
