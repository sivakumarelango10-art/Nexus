# NEXUS AI — Implementation Tracker

_Resumable record of the master specification. Started 2026-12-06. Update the status column and
the "Next step" line whenever work lands. Status: ✅ done and verified · 🟡 partial · ⬜ not started ·
🔒 blocked on the owner._

## How to resume

1. `git pull`, then `uv sync`; `uv run ruff check backend tests`, `uv run pyright`, `uv run pytest`.
2. `uv run nexus jobs` and check for a STOP file at `data/STOP` (`uv run nexus resume` clears it).
3. Read §Open work top-down; take the first ⬜/🟡 row whose dependencies are ✅.
4. Never kill a running scan; use `nexus stop` (the worker exits between jobs) when you need it idle.
5. Keep `NEXUS_CYCLE_AUTO_RECOVER=false` and `NEXUS_AI_QUOTA_SCOPE=provider`.

## Stage status

| Stage | Item | Status | Evidence / where |
|---|---|---|---|
| 0 | Audit of repo, processes, worker, jobs, tasks, other agents | ✅ | `docs/MASTER_SYSTEM_AUDIT.md` |
| 0 | Production readiness + release decision | ✅ | `docs/PRODUCTION_READINESS.md` |
| 1 | Coverage model: applicable/completed/skipped/timed-out, per-category install/lint/type/test/build/security, coverage %, confidence | ✅ | `intelligence/coverage.py`, `tests/unit/test_scan_coverage.py` |
| 1 | States queued/cloning/installing/scanning/partial/clean/findings/empty/failed/cancelled | ✅ | job status + `summary.phase` + `summary.result`; `cancelled` for queued jobs (`JobQueue.cancel`) |
| 1 | Never clean / never 100 when incomplete | ✅ | `capped_health`; stored scans reassessed (`nexus scan --reassess`) |
| 1 | Verify `13e372b`, rescan the 10 named repositories | ✅ | all 10 complete: 8 at 100 % coverage / high confidence, 2 empty (see §Rescan) |
| 1 | Scheduling: leases, heartbeats, checkpoints, retries, interrupted recovery | ✅ | `orchestrator/queue.py`, `worker._with_heartbeat`, `recover_interrupted_scans` |
| 1 | Cancel a **running** scan | ✅ | `nexus jobs --cancel ID`, `POST /api/jobs/{id}/cancel`; stops between sandbox steps, stored as `cancelled` (`test_scan_coverage.py`) |
| 1 | Package-manager compatibility (pnpm 9–12, npm, workspaces) | ✅ | config env vars instead of version-specific flags; workspace members installed by the root |
| 1 | Shared, integrity-checked dependency cache for slow networks | ✅ | `execution/depcache.py`: install steps only, no repository code runs; integrity error wipes and reruns; size cap enforced after every cycle (`8430829`); live hit 12.1 s → 5.4 s ([DOCKER_SANDBOX](DOCKER_SANDBOX.md)) |
| 1 | Fleet state of every repository (fresh/partial/empty/failed/legacy/outdated/running/never) and refresh of the stale ones | ✅ (refresh done 2026-12-07: 27/27 rescans, `docs/FLEET_FINDINGS.md`) | `intelligence/fleet.py`, `nexus fleet [--refresh]`, `GET /api/fleet`, `tests/unit/test_fleet.py`. 2026-12-07 01:34 local: 43 repositories: 9 fresh (6 clean, 3 findings), 2 partial, 2 empty, 30 legacy; 34 scans queued for the 02:00 cycle. Results recorded here only once the cycle has run |
| 1 | Qraftly, Theervu AI, Storeside findings investigated with evidence-backed proposals (no repository modified) | ✅ | `docs/FLEET_FINDINGS.md`: qraftly = scanner false positive (fixed `52abd6f`); theervu-ai = unused Prisma 7/8 mismatch (2 proposals); storeside = ESLint lint-scope gap, reclassified low (`0b3663c`) + repo proposal; storeside root test = stale-scan artifact (rescan #92) |
| 2 | Security findings with evidence | ✅ | `secrets_scan.classify`, `ScanFinding.evidence` |
| 2 | False-positive / accepted-risk management | ✅ | `intelligence/triage.py`; CLI, API, dashboard form via `/control/findings` (e2e: triage round-trip, cross-origin refused) |
| 3 | AI routing/failover without quota evasion | ✅ | `ai/router.py` (`NEXUS_AI_QUOTA_SCOPE`), `tests/unit/test_ai_router.py` |
| 3 | Owner decision on the 15 declared quota groups | 🔒 | confirm whether any are genuinely separate entitlements; otherwise leave `provider` scope |
| 4 | Multi-agent orchestration: 10 roles, typed messages, ownership, checkpoints, retries, cancellation, concurrency/role limits, timeouts, AI budgets, recovery, audit | ✅ | `backend/nexus/agents/`, `docs/AGENT_SYSTEM.md`, `tests/unit/test_agents.py` (26 tests: parallel overlap, locks, two runtimes, crash recovery, duplicate goals/messages, retries, timeout, cancel, budget, STOP/deadline, agents vs jobs, repair end-to-end merged on a fake fixture, replanning) |
| 4 | Multi-agent run against real GitHub + Ollama | ✅ | 2026-12-06 `repo_review` of the fixture, goals 1–3 against the live database: 8/8 tasks each, max 3 in parallel, verdict `comment` (no CI). Goal 2 crossed a real Modern Standby (00:36–00:56 local): the architect's lease expired, it was recovered and re-run, and the goal still succeeded. Goal 3 produced a clean local-model summary after the prompt fix |
| 5 | Autonomous repair with an end-to-end proof in the test repo | ✅ (earlier evidence) | fixture PR #1 merged (Phase 10); not re-run this session |
| 6 | PR workflow and safe merge | ✅ (earlier evidence) | `github/writer.py`, risk gate, SHA pinning; fixture only |
| 7 | Project creation | ✅ templates (real sandbox) / 🔒 live repository | `creator/`; weekly cap 1; `pytest -m docker` builds and tests all 3 templates (fixed Node 22 test script, `b92d543`); creating a real repository waits for approval #3 |
| 8 | Daily planner | 🟡 | `plan_daily_cycle` (scan budget, repair, merge, create); no priority learning |
| 9 | 3D command centre | ✅ | UI gates in `e2e/gates.spec.ts`, including Workflow O (scene follows a backend event it did not cause, `ae6f1ac`) |
| 10 | Long-term memory: architectures, verified bugs, fixes, failed fixes, decisions, instructions, execution history, policies; ranked recall with provenance, dedupe, correction, deletion, secret exclusion | ✅ | `backend/nexus/memory/`, `docs/MEMORY_SYSTEM.md`, `tests/unit/test_memory.py` (19 tests) + agents end-to-end (a failed fix reaches the next developer's prompt); CLI `nexus memory`, API `/api/memory*`, dashboard **Memory** (e2e round trip + refusals) |
| 10 | Memory against the live database + real Ollama | ✅ | 2026-12-06: backup `nexus-20261206-194456.db` verified **before** the table was added; reviews of fixture, qraftly, theervu-ai, storeside (goals 4–7, 32/32 tasks) stored 28 entries, all embedded with `nomic-embed-text` (768-d). Semantic search ranked the real findings first (0.849 qraftly `.env.example` URL, 0.862 theervu-ai Prisma mismatch). 12 smell-level lint entries were recorded as bugs by mistake; filter fixed to `confirmed`/`probable` and the 12 forgotten (audited) |
| 11 | Notifications | 🟡 | dashboard + desktop live; 🔒 email/Telegram need owner credentials and one real send |
| 12 | Security hardening | ✅ | `SECURITY_MODEL.md`; CSRF/DNS-rebinding closed (`150f1cd`) |
| 12 | Security scans of NEXUS itself | ✅ | 2026-12-07: `pip-audit` on the locked Python dependencies: no known vulnerabilities. `npm audit` (dashboard, all and production): 0. `bandit -ll` on `backend/nexus` (12 352 lines): 0 high, 4 medium, all false positives (3 × `/tmp` inside the sandbox container, which is a tmpfs; 1 × the string `0.0.0.0` in a list of host names to match). NEXUS's own secret scanner on the committed tree: 8 hits, all synthetic detector-test inputs in `tests/` |
| 13 | Reliability: log rotation | ✅ | `nexus.jsonl` RotatingFileHandler; `rotate_logs` (10 MB × 5) for redirected logs at each cycle start |
| 13 | Reliability: backup + restore test | ✅ | `nexus backup --verify-restore`; real drill passed |
| 14 | Hybrid operation | ✅ | `docs/DEPLOYMENT.md`: local installation + secret-free `public-snapshot` workflow (scheduled run succeeded 2026-12-07); CI green |
| 15 | QA workflows A–Q | 🟡 | `docs/TESTING_AND_QA.md` §3: A–I, L, N, O, Q verified; J running; K, M, P partly blocked on the owner (approval #3, an on-time 02:00 run, email/Telegram credentials) |
| 16 | Autonomy modes 1–5, global + per-repository + per-operation policy, risk/size/PR limits, rollback policy | ✅ | `core/policy/autonomy.py`; `docs/AUTONOMY.md`; `tests/unit/test_autonomy.py` |
| 16 | Approval workflow (pinned to diff hash / head SHA / repo name), enforced again in the GitHub writer | ✅ | `autonomy/approvals.py`, `github/writer.py`; CLI `nexus approvals`, API, dashboard (e2e round-trip) |
| 16 | Approval pipeline under failure: verification failure, new security finding, diff changed after approval, PR head changed after approval, CI failure, stale approval, duplicate approval, worker interruption, rollback, GitHub rate limit | ✅ (simulated GitHub) | `tests/unit/test_approval_failures.py` (17 tests, each fix mutation-checked); `docs/AUTONOMY.md` §4 "When something goes wrong". New guards: approved-diff integrity check before any write, resumable publish, writer rate-limit detection (approval not used up), interrupted-repair recovery. Not exercised against real GitHub (it would need a deliberately failing real PR) |
| 16 | Kill switch (stop + mode 1 + cancel queued + cancel running) and audit history | ✅ | `autonomy/control.py`; CLI, API, dashboard (e2e) |
| 16 | Approved action executed against real GitHub | ✅ | 2026-12-06: fixture at repository mode 3, `nexus fixture e2e` stopped at approval #1 (no PR); approved from the Autonomy page → PR #2 opened, merge approval #2 requested on its own, pinned to head `2ce1539`; approved → merged `d2bea17`, branch deleted, rescan clean, audit chain OK; fixture policy reset to its default afterwards |
| 17 | Docs: README, ARCHITECTURE, OPERATIONS, SECURITY_MODEL, DECISION_LOG, AI_PROVIDER_STRATEGY, REPOSITORY_SCANNING, CHANGELOG | ✅ | `docs/`, `CHANGELOG.md` |
| 17 | Docs: the 25 required documents | ✅ | listed in `docs/ACCEPTANCE_MATRIX.md` §5; `docs/RELEASE_NOTES.md`; API reference generated from the code |
| 17 | Docs: AUTONOMOUS_REPAIR, USER_GUIDE | ✅ | `docs/AUTONOMOUS_REPAIR.md`, `docs/USER_GUIDE.md` (written from the code and dashboard pages) |
| 18 | Unattended proof: first 02:00 run, reboot | 🟡 real catch-up / 🔒 on-time run, reboot | 2026-12-07 02:00: **did not run.** The laptop was on battery (40 %, `PowerOnline=False`) and the task has `DisallowStartIfOnBatteries=true` ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)). Once on mains power the same morning, the scheduled catch-up ran cycle #1 (backup, plan, worker) and exposed the Docker/postponement gaps fixed in this release. The owner keeps the PC plugged in; the power policy stays unchanged. Still to observe: an on-time 02:00 run and a reboot |
| 9 | Displayed data is real | ✅ | 2026-12-07: the API on the live database matches direct database counts (43 repositories, fleet 43, 16 active memories, 7 agent goals, 0 pending approvals, 2 repair jobs, 0 unread notifications, audit chain OK); the dashboard source has no mock/sample data and fetches every panel with `cache: "no-store"`. The e2e suite uses seeded data on its own server by design |

## Rescan (Stage 1)

Queued 2026-12-06 after the 39-repository worker exited by itself (jobs #40–#56). Repositories
were re-queued whenever a rescan exposed a scanner bug, and the bug was fixed first. The worker was
only ever paused between jobs (`nexus stop`); no running scan was killed.

| Repository | Before (stored scan) | Final result | Coverage | Confidence | Checks | Health | Actionable findings |
|---|---|---|---|---|---|---|---|
| qraftly | partial, 0 % (install timeout) | findings | 100 % | high | 3/3 | 94 | 1: password URL in `.env.example` (probable) |
| theervu-ai | partial, 0 % (Prisma step) | findings | 100 % | high | 3/3 | 94 | 1: Prisma CLI 8 rc vs `@prisma/client` 7 (real repo defect) |
| zyrocore | — | clean | 100 % | high | 4/4 | 100 | 0 |
| (a private repository) | — | clean | 100 % | high | 2/2 | 100 | 0 |
| SHADOW-HUNT | partial, 14 %, health 88 | clean | 100 % | high | 8/8 | 100 | 0 |
| SINC-CRM | partial, 38 %, health 92 | clean | 100 % | high | 14/14 | 100 | 0 (an interim TS2305 was a scanner ordering artifact, fixed in `b456510`) |
| storeside | partial, 43 %, health 66 | findings | 100 % | high | 8/8 | 70 | 3: ESLint `parserOptions.project` misses `vitest*.config.ts`; root test run fails offline |
| elanxzzagent | failed (clone) | empty | — | none | 0/0 | — | 0 (no commits) |
| github-account-picker-test | failed (clone) | empty | — | none | 0/0 | — | 0 (no commits) |
| restaurant | findings, health 67 | clean | 100 % | high | 4/4 | 100 | 0 |

Scanner bugs found and fixed by this rescan:

- pnpm fetch timeouts on a slow link
- pnpm 12 rejecting `--fetch-retries`
- workspace members installed one by one with npm (`workspace:*`)
- `pnpm` missing from PATH inside package scripts
- ESLint linting NEXUS's own `.nexus` cache
- Prisma 8 has no `generate`
- setup steps ordered after checks in workspaces (false TS2305)

## Next step

1. After 2026-12-08 02:00, confirm an on-time cycle (`uv run nexus doctor`, or Notifications →
   Nightly cycle runs). Stage 18.
2. Owner decisions: approval #3 (`create_repo`), email/Telegram credentials and one real test
   send, the quota groups (stage 3).
3. Fleet rescan done (27/27, 2026-12-07). Next refresh comes from the daily cycle.
4. A real Windows reboot test, with the owner (plan: `docs/SCHEDULER_OPERATIONS.md` §6a).
