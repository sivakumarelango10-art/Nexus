# NEXUS AI — Production Readiness

_Assessed 2026-12-06 against the master specification. "Pass" means verified in this repository with
the evidence named; "Not verified" means it may work but no evidence exists yet. Nothing here is
assumed from earlier reports without being re-checked, unless marked "earlier evidence"._

## Release decision

**CONDITIONALLY READY**, for this scope only:

- unattended, read-only scanning and health reporting of all owned repositories;
- notifications through the dashboard and Windows desktop toasts;
- autonomous repair, PRs and auto-merge **limited to the private fixture repository**
  (`NEXUS_WRITE_ALLOWLIST` empty).

**NOT READY** for autonomous changes to real repositories, multi-agent operation or autonomy
modes 1–5. Those parts are not built (see `IMPLEMENTATION_TRACKER.md`).

Conditions that must hold before relying on the system unattended:

1. The first scheduled 02:00 cycle (2026-12-07) completes and appears under Nightly cycle runs. It
   has never fired yet.
2. If email or Telegram alerts are wanted, the owner stores the credentials and sends one real
   test alert. Until then those channels are **not** working claims.
3. Keep `NEXUS_AI_QUOTA_SCOPE=provider` unless each extra Gemini/Groq group is a genuinely
   separate entitlement under the provider's terms.

## Release gates

| Gate | Requirement | Result | Evidence |
|---|---|---|---|
| A. Security | Untrusted code only in hardened Docker; tokens never logged; write policy fail-closed; control endpoints need a token | **Pass** | `tests/unit/test_phase2_scanning.py` (sandbox flags), `test_policy.py`, `test_redaction.py`, `test_recovery_actions.py`, `test_finding_triage.py` (401 without token) |
| B. Scan truthfulness | Never "clean" or 100 on an incomplete scan; explicit coverage, confidence and per-category state | **Pass** | `test_scan_coverage.py` (16 tests); live: zyrocore `clean/high`, qraftly `partial/low`, no partial scan scores 100 after reassessment |
| C. Findings quality | Evidence per finding; false-positive and accepted-risk triage that persists and is audited | **Pass (CLI/API)**, dashboard buttons missing | `test_finding_triage.py`; `nexus findings REPO --triage ID --as false_positive --reason …` |
| D. AI provider policy | No key/project/account rotation on rate limits; private code stays local | **Pass** | `test_ai_router.py::test_429_never_rotates_to_another_project_or_account_by_default`, `test_private_request_stays_local` |
| E. Reliability and recovery | Leases + heartbeat, retries with backoff, interrupted runs never succeed, missed-cycle recovery, consistent backups, restore drill | **Pass** | `test_orchestrator.py`, `test_scan_coverage.py` (heartbeat, interrupted scans), `test_recovery_actions.py`, `test_backup.py`; real restore drill OK (177 audit entries) |
| F. Notifications | Dedupe, escalation, retry, never crash the worker; each channel proven | **Partial** | dashboard + desktop live-verified; email/Telegram code-tested with fakes only |
| G. Dashboard UI gates | Zero console errors, CLS 0, WebGL loss recovery, reduced motion, axe, overflow | **Pass** at the time of the last e2e run (see tracker) | `apps/dashboard/e2e/gates.spec.ts` |
| H. Unattended operation | Survives sign-out/reboot; scheduled cycle runs; wake-to-run | **Not verified** | task registered with WakeToRun; no real overnight or reboot run observed yet |

## Known limitations (accepted for this release)

- Dependency installs depend on network speed. On this host (~220 KB/s) large Node installs can
  still time out; those scans are reported partial with an environment note, never as clean.
- A running scan cannot be cancelled mid-step. Queued jobs can be cancelled; the emergency stop
  halts the worker before its next job.
- Shell-redirected logs are not rotated (small today).
