# QA workflows A–I

These are the integration workflows from the project specification (§19.3). For each one, this
file lists which automated tests run every step, and what real-world evidence exists.
"Simulated" means the in-memory GitHub (`tests/fake_remote.py`) or fake AI providers; "real"
means the owner's GitHub account, local Ollama and Docker on this PC.

Run everything: `uv run pytest` (backend), then `npm test` and `npm run e2e` in
`apps/dashboard`. Real GitHub checks are opt-in: `uv run pytest -m live`.

| | Workflow | Automated (every run) | Real-world evidence | Not covered |
|---|---|---|---|---|
| A | Discovery: auth → discover → paginate → persist | `tests/integration/test_discovery.py` (full inventory, no write request ever sent, revoked repository marked missing then back, owner mismatch aborts before storing, rate budget defers and resumes, rate limit mid-enrichment is partial); `tests/unit/test_github_client.py` (Link-header pagination, retries, rate-limit tracking, write methods refused); `tests/unit/test_auth.py` | `nexus discover` against the owner's account: 43 repositories stored; `uv run pytest -m live` | — |
| B | Scanning: clone → classify stack → install → scan → coverage → store → dashboard | `tests/unit/test_phase2_scanning.py` (hardened sandbox, offline code execution, installs, parsers, workspaces, Prisma, empty vs failed); `tests/unit/test_scan_coverage.py` (coverage, confidence, health cap, phases, interruption, cancel); e2e "repository scan coverage: complete vs partial is explicit" | Rescan of 10 named repositories, 8 at 100 % coverage and 2 empty (`IMPLEMENTATION_TRACKER.md` §Rescan); `nexus fleet` state of all 43 | The remaining 34 rescans are queued; results only once they have run |
| C | Bug detection: scan → finding → evidence → severity → dashboard → notification | Parser and secret-evidence tests in `test_phase2_scanning.py`; `tests/unit/test_finding_triage.py`; `test_notifications.py::test_critical_findings_alert_once_per_set_and_stay_quiet_once_acknowledged`; e2e "finding triage" | Qraftly, Theervu AI and Storeside findings with evidence; two false positives traced to the scanner and fixed (`docs/FLEET_FINDINGS.md`) | — |
| D | Repair: finding → investigate → branch → fix → tests → review → PR | `tests/unit/test_repair.py` (end to end, critical paths blocked, existing repo = proposal only, rollback); `tests/unit/test_agents.py` (the same through the ten agents, replanning with the tester's feedback, failed fixes from memory); `tests/unit/test_approval_failures.py` | Private fixture: PR #1 merged automatically (Phase 10); PR #2 opened and merged after two dashboard approvals (2026-12-06) | No write to any real repository of the owner (by design: outside the write scope) |
| E | GitHub: PR → CI → review → merge eligibility → merge or approval | `test_repair.py::test_merge_gate_conditions` (risk, verification, pinned SHA, files, author, CI pending, failed and passed, mergeability, auto-merge off); `test_approval_failures.py` (CI failure then pass, head changed after approval, rate limit during merge); `test_autonomy.py` (assist and controlled modes) | Fixture PR #2: merge waited for an approval pinned to the head SHA, then merged `d2bea17` | The fixture has no CI workflow, so a real failing CI run has not been observed (simulated only) |
| F | Recovery: interrupted cycle → health check → notification → dashboard → confirmation → safeguards | `test_notifications.py` (missed and interrupted cycles, alive-but-silent, recovery off by default, catch-up window, stop, duplicates, never re-running a completed cycle); `tests/unit/test_recovery_actions.py`; e2e "missed-run recovery: plan, confirm step, one request only"; worker and lease recovery in `test_orchestrator.py`, `test_scan_coverage.py`, `test_agents.py`, `test_approval_failures.py` | `data/evidence/recovery-live.png` (dashboard recovery flow); agent lease recovered after a real Modern Standby (goal 2, 2026-12-06) | The first scheduled 02:00 cycle and a real reboot (pending, see the tracker) |
| G | Notification: event → record → delivery → retry → acknowledge | `test_notifications.py` (sanitising, retry with backoff, permanent failure, dedupe and escalation, acknowledgement, muting, retention, Telegram token never leaked, SMTP, desktop); e2e "notification centre" | Desktop toast delivered live (`data/evidence/notifications-live.png`) | Email and Telegram: not configured, so never delivered for real |
| H | AI failover: primary unavailable → fallback → completion or clear failure | `tests/unit/test_ai_router.py` (a 429 cools the whole provider down and the request completes on another provider; private code stays local; all down → `RoutingFailure` with every attempt; prompt redacted) | Real runs on local Ollama (`qwen3:4b`, `nomic-embed-text`); `data/reports/ai_benchmark.json` | A real cloud-provider outage has not been observed |
| I | Project creation: research → duplicate check → score → create private → initialise → test → document | `tests/unit/test_creator.py` (scoring and name rules, sanitised templates, generate and create a private project, existing name rejected); `test_autonomy.py` (creation needs an approval pinned to the name) | — | Not run against real GitHub: creating a repository on the owner's account needs the owner's approval |

## Section 19.4 simulations

| Simulation | Where |
|---|---|
| Invalid GitHub authentication | `test_notifications.py::test_job_failures_map_to_the_right_alert` (401), `tests/integration/test_discovery.py` |
| Rate limits | `test_github_client.py`, `test_discovery.py`, `test_approval_failures.py` (writer, publish, merge) |
| Provider outages | `test_ai_router.py` |
| Worker termination | `test_orchestrator.py` (expired lease), `test_agents.py` (crash recovery), `test_approval_failures.py` (publish cut off) |
| Database interruption | `test_backup.py` (restore drill on a temporary database); `test_notifications.py` (backup integrity failure stops the cycle) |
| Installation failure | `test_scan_coverage.py`, `test_phase2_scanning.py` (network timeout is environment, not a defect) |
| Network disconnection | `test_github_client.py` (network error retried then raised) |
| Failed CI | `test_repair.py`, `test_approval_failures.py` |
| Merge conflict | `test_repair.py::test_merge_gate_conditions` (`mergeable: false`) |
| Duplicate scheduler trigger | `test_notifications.py::test_second_cycle_is_skipped_while_one_runs` |
| Emergency stop | `test_repair.py::test_stop_file_blocks_writer`, `test_autonomy.py::test_kill_switch`, e2e emergency stop |
| Recovery request replay | `test_notifications.py::test_recovery_respects_catchup_window_stop_and_prevents_duplicates`, e2e "one request only" |
