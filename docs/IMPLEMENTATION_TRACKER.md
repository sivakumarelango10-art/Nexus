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
| 1 | Verify `13e372b`, rescan the 10 named repositories | ✅ / 🟡 | see §Rescan |
| 1 | Scheduling: leases, heartbeats, checkpoints, retries, interrupted recovery | ✅ | `orchestrator/queue.py`, `worker._with_heartbeat`, `recover_interrupted_scans` |
| 1 | Cancel a **running** scan | ✅ | `nexus jobs --cancel ID`, `POST /api/jobs/{id}/cancel`; stops between sandbox steps, stored as `cancelled` (`test_scan_coverage.py`) |
| 1 | Package-manager compatibility (pnpm 9–12, npm, workspaces) | ✅ | config env vars instead of version-specific flags; workspace members installed by the root |
| 1 | Shared, integrity-checked dependency cache for slow networks | ⬜ | must not let one repository's container write into another's cache |
| 2 | Security findings with evidence | ✅ | `secrets_scan.classify`, `ScanFinding.evidence` |
| 2 | False-positive / accepted-risk management | ✅ | `intelligence/triage.py`; CLI, API, dashboard form via `/control/findings` (e2e: triage round-trip, cross-origin refused) |
| 3 | AI routing/failover without quota evasion | ✅ | `ai/router.py` (`NEXUS_AI_QUOTA_SCOPE`), `tests/unit/test_ai_router.py` |
| 3 | Owner decision on the 15 declared quota groups | 🔒 | confirm whether any are genuinely separate entitlements; otherwise leave `provider` scope |
| 4 | Multi-agent orchestration | ⬜ | single worker today; design needed (planner/scanner/repairer roles over the job queue) |
| 5 | Autonomous repair with an end-to-end proof in the test repo | ✅ (earlier evidence) | fixture PR #1 merged (Phase 10); not re-run this session |
| 6 | PR workflow and safe merge | ✅ (earlier evidence) | `github/writer.py`, risk gate, SHA pinning; fixture only |
| 7 | Project creation | ✅ (fake GitHub) | `creator/`; weekly cap 1 |
| 8 | Daily planner | 🟡 | `plan_daily_cycle` (scan budget, repair, merge, create); no priority learning |
| 9 | 3D command centre | ✅ | UI gates in `e2e/gates.spec.ts` |
| 10 | Long-term memory | ⬜ | Ollama `nomic-embed-text` available; nothing built |
| 11 | Notifications | 🟡 | dashboard + desktop live; 🔒 email/Telegram need owner credentials and one real send |
| 12 | Security hardening | ✅ | `SECURITY_MODEL.md`; CSRF/DNS-rebinding closed (`150f1cd`) |
| 13 | Reliability: log rotation | ✅ | `nexus.jsonl` RotatingFileHandler; `rotate_logs` (10 MB × 5) for redirected logs at each cycle start |
| 13 | Reliability: backup + restore test | ✅ | `nexus backup --verify-restore`; real drill passed |
| 14 | Hybrid operation | 🟡 | `docs/HYBRID_DEPLOYMENT.md` (design); not exercised |
| 15 | QA workflows A–I | 🟡 | unit + e2e suites; no scripted A–I walkthrough yet |
| 16 | Autonomy modes 1–5, per-repository policies | ⬜ | today: allowlist + fixture + auto-merge flags |
| 17 | Docs: README, ARCHITECTURE, OPERATIONS, SECURITY_MODEL, DECISION_LOG, AI_PROVIDER_STRATEGY, REPOSITORY_SCANNING, CHANGELOG | ✅ | `docs/`, `CHANGELOG.md` |
| 17 | Docs: INSTALLATION, CONFIGURATION, RECOVERY, BACKUP_RESTORE, TROUBLESHOOTING | 🟡 | content exists in OPERATIONS.md §1–2, §3a–3c, §6 (restore drill added); not yet split into separate files |
| 17 | Docs: AUTONOMOUS_REPAIR, USER_GUIDE | ⬜ | repair flow is described in ARCHITECTURE/SECURITY_MODEL only |
| 18 | Unattended proof: first 02:00 run, reboot | 🔒 | wait for 2026-12-07 02:00; do not claim before it happens |

## Rescan (Stage 1)

Queued 2026-12-06 after the 39-repository worker exited by itself: jobs #40–#49.

_Results are filled in below as they complete._

## Next step

Finish the rescan with the network-tolerant install flags, record the table above, then build the
dashboard triage buttons (Stage 2) and a cooperative cancel for running scans (Stage 1).
