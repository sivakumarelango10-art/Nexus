# NEXUS 2.0 — Production Acceptance Criteria

> **Principle:** CI passing alone **never** certifies production readiness. Every criterion below requires reproducible evidence (test output, remote commit SHA, screenshot, or drill log) recorded against the exact release commit.

---

## 1. Per-Milestone Quality Gates (Mandatory for Every PR)

1. Backend unit & integration tests (`uv run pytest`).
2. Static analysis & linting (`ruff check backend tests`).
3. Type checking (`pyright` — zero errors).
4. Dashboard lint, typecheck, unit tests, and production build (`npm run lint`, `typecheck`, `test`, `build`).
5. Secret scan (`0` findings; no `.env`, keys, tokens, or PII committed).
6. Playwright UI/a11y/visual checks for touched dashboard routes (added to CI in M3).
7. Relevant Docker sandbox tests for execution/repair/scanner changes.
8. Failure-injection tests for state machines, approvals, updater, or recovery changes.
9. Independent security review & green GitHub Actions CI (`backend`, `dashboard`).
10. Accurate documentation & commit SHA / PR link / owner review before merge.

---

## 2. NEXUS 2.0 Production Acceptance Matrix (14 Mandatory Criteria)

| # | Criterion | Verification Method & Required Evidence | Target Milestone | Baseline Status |
| --- | --- | --- | --- | --- |
| 1 | **Verified real autonomous repository repairs** | End-to-end repair on a real authorized repo (`storeside` ESLint `outside-tsconfig`) using live AI, Docker sandbox verification, reviewer check, and human-approved push/PR | M2 | Pending M1 merge + owner auth |
| 2 | **Exact remote commit readback** | `verify_remote_push()` checks remote ref SHA, parent commit SHA, changed paths, and diff contents via separate `READ` credential; audit event records `remote_verified=true` | M2 | Implemented; verified on sandbox fixture, pending real repo |
| 3 | **Recovery after interrupted work** | Kill/cancel mid-worker, mid-Docker, and mid-push (`OperationIntent` `uncertain`/`reconciliation_required`); confirm container cleanup and exact read-only reconciliation | M1 / M2 | Docker cancellation verified; `branch_push` approval reconciliation added in M1 |
| 4 | **No unauthorized `main`-branch changes** | Active GitHub rulesets (`deletion`, `non_fast_forward`, `pull_request`, `required_status_checks`) verified live; `WritePolicy.check_branch()` + `GitHubWriter` block direct default-branch pushes | All | Verified active on `Nexus`, `storeside`, `restaurant`, `safeguard` |
| 5 | **Correct `STOP` behaviour** | With `STOP` active, verify scans, repairs, branch pushes, PRs, merges, computer-control actions, maintenance cycles, and self-updates fail closed and active actions cancel | M1 / M7 / M9 | Verified for repo pipeline; self-updates and self-repair tested (M9, in review); pending M7 |
| 6 | **Correct human approval behaviour** | Verify `branch_push` (for `> max_risk`/`max_files`/`max_lines`), `open_pr`, `merge`, `create_repo`, and privileged computer actions require explicit unexpired pinned one-time approval; replay, mismatch, and expiry fail closed | M1 / M7 | `open_pr`/`merge`/`create_repo` verified; `branch_push` added in M1 |
| 7 | **Chat routing & manual agent selection** | Tests prove `AUTO` produces structured route (`agent`, `intent`, `confidence`, `required_context`, `delegation_plan`), multi-agent goes via `Manager`, and `MANUAL` never overrides selected specialist; streaming, cancel, retry, attachments, and separation from `agent_messages` pass | M4 | Not yet built |
| 8 | **Voice integration & interruption** | Mock WebSocket tests cover `Saaras v4` STT partials/VAD, `bulbul:v4-flash` TTS streaming, barge-in interruption, speaker/language switch, error recovery, and zero browser exposure of `SARVAM_API_KEY`; live smoke test once owner supplies key | M6 | Not yet built |
| 9 | **Computer-control permission & audit** | Policy denial tests for unapproved workspaces, elevation, permanent deletion, security/credential changes, untrusted repo/web instructions, `STOP` cancellation, timeout enforcement, and complete audit logging | M7 | Not yet built |
| 10 | **Research source & injection resistance** | Unit/integration tests verify stored URL/title/access time/excerpt/claim/confidence/trust tier, SSRF denial (loopback/RFC1918/metadata), separation of verified facts/conflicts/hypotheses/recommendations, and prompt-injection payloads treated strictly as data | M5 | Partly: address checks, injection, privacy and stored sources are tested (`tests/unit/test_research.py`); claims with confidence are not built |
| 11 | **Learning-data provenance & evaluation** | Tests reject unverified patches and `FakeRemote` runs from training sets, prove secret/PII scrubbing, deterministic train/val/test splits, private-code export blocking, held-out benchmark comparison, and rollback | M8 | Not yet built |
| 12 | **Safe updater rollback** | Failure-injection tests break staging migration, unit test, and health probe; verify running installation stays untouched, DB backup restores cleanly, and updater rolls back automatically | M9 | Built, in review (PR): `tests/unit/test_updater.py`, and a rehearsal with the real commands on a throwaway installation ([SELF_CARE](SELF_CARE.md)) |
| 13 | **No unresolved critical security or P0/P1 UI issues** | Clean security audit + all P0/P1 items in [UI_BUG_REGISTER.md](UI_BUG_REGISTER.md) closed with regression tests and green Playwright + axe runs | M3 / M10 | Open P1 UI bugs documented in `UI_BUG_REGISTER.md` |
| 14 | **Verified backup restoration & service recovery** | Execute `nexus backup` + `verify_restore()` into scratch DB, confirm `PRAGMA integrity_check` + `audit-verify` OK, and confirm clean API + dashboard restart reloads latest commit SHA | M2 / M9 | Backup drill exists; API reload check required before M2 |

---

## 3. Operational Readiness Notes (Baseline 2026-12-21)

- **Stale API server observation:** Running `nexus.exe serve` (PID `14832` on `127.0.0.1:8765`) started at `2026-12-21 08:43:09 AM` IST, **before** PR #7, #8, and #9 merged. Restart cleanly after merging M1 so live API/dashboard traffic runs the current commit.
- **`STOP` status discrepancy observed at 13:37 IST:** Audit log `#1048` (`2026-12-21T07:19:27Z`, `actor='api'`, `action='emergency.resume'`) removed `F:\Nexus\data\STOP` (no jobs/scans/repairs ran afterward). `F:\Nexus-E2E\data\STOP` remains active and `\NEXUS AI daily cycle` remains `Disabled`. Owner confirmation required before lifting/acting on production state.
