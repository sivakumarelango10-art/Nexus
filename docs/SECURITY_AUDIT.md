# Security audit — 2026-12-07

Scope: the NEXUS AI repository (backend, dashboard, CI workflows, git history) and its runtime
data on the owner's machine (`data/logs`, `data/database`, `data/reports`, `data/evidence`).
The threat model and the invariants being checked are in [SECURITY_MODEL.md](SECURITY_MODEL.md);
approval rules are in [APPROVAL_AND_SECURITY.md](APPROVAL_AND_SECURITY.md).

Every result below comes from a command run on 2026-12-07 against commit `4d052de` plus the
fixes listed under "Changed by this audit". Re-run the commands in the last section to refresh it.

## Summary

**Re-run 2026-12-07 17:05 IST** on the evening working tree (before its commit): pip-audit on
`uv export --no-dev`: no known vulnerabilities. `npm audit` (prod and all): 0. bandit
(13,599 LoC): 0 High, the same 4 Medium as below (`sandbox.py` B108 ×3, `secrets_scan.py`
B104), 16 Low. `gitleaks git .`: no leaks. `gitleaks dir data/logs`: no leaks. zizmor
(offline): no findings (4 suppressed, as before). New code in this pass: the task wrapper's
`signal` and `end` lines carry no environment values. Health-check and delivery errors pass
through `nexus.redaction` (`describe_error`, `clean`), tested with a token-shaped string.

| Area | Tool / method | Result |
|---|---|---|
| Python dependencies | `pip-audit` on `uv export --no-dev` | **0 known vulnerabilities** |
| Dashboard dependencies | `npm audit` (prod and all) | **0 vulnerabilities** |
| Python static analysis | `bandit -r backend/nexus` (13,240 LoC) | 0 High, 4 Medium (all false positives, below), 16 Low |
| CI workflows | `zizmor` 1.33.1 (offline) | **0 findings** after the fixes below (before: actions on mutable tags, persisted checkout token) |
| Secrets in git history | `gitleaks git .` (8.30.1, full history) | 4 hits, **all false positives** (below); 0 unreviewed on 2026-12-07 15:27 IST |
| Secrets in runtime data | `gitleaks dir` on logs, reports, evidence, database | logs/reports/evidence clean; 1 database hit is a finding fingerprint, not a credential |
| Tracked secret files | `git ls-files` for `.env`, keys, credentials | only `.env.example` (all values empty, checked across history) |
| API write surface | AST check of `backend/nexus/api/app.py` | **19 / 19** state-changing endpoints call `require_token` (constant-time compare, fails closed when no token is configured) |
| GitHub client | code review of `github/client.py` | every request passes `READ_METHODS`; anything else raises `ReadOnlyViolation` |
| Sandbox isolation | code review of `execution/sandbox.py` | uid 10001, `--cap-drop ALL`, `no-new-privileges`, read-only root FS, pids/CPU/memory limits, `--network none` for every step that runs repository code |

No open High or Critical issue in NEXUS itself.

## Changed by this audit

1. **CI actions pinned to commit SHAs** (`.github/workflows/ci.yml`, `public-snapshot.yml`).
   The SHAs are the ones the previous tags resolved to on 2026-12-07, so the code that runs is
   unchanged:
   - `actions/checkout` 11d5960… (v4.4.0)
   - `astral-sh/setup-uv` d4b2f3b… (v5.4.2)
   - `actions/setup-node` 49933ea… (v4.4.0)
   - `actions/upload-artifact` ea165f8… (v4.6.2)

   A moved or compromised tag can no longer change what CI executes.
2. **`persist-credentials: false`** on every checkout. No job pushes, so the job token is no
   longer left in `.git/config` for later steps (`uv sync`, `npm ci`, the test suite) to read.
3. **`.gitleaksignore`** records the reviewed false positives by fingerprint (four since the
   afternoon review), so a future scan shows only new hits.

Earlier in this release (CHANGELOG "Unreleased: unattended cycle"):
- A repository-shipped `.nexus/` folder is discarded before the sandbox copy runs.
- The Python tool venv is created from `/tmp` with `python -I`, so a repository cannot
  shadow the standard library during tool installation.
- The dependency cache is mounted only for install steps, keyed by lockfile hash, and wiped on
  an integrity error.

## Follow-up review (2026-12-07 afternoon)

Found while verifying the release after a real Windows restart. Each fix has a regression test.

| ID | Severity | Finding and evidence | Exploitability / impact | Fix | Regression test | Residual risk |
|---|---|---|---|---|---|---|
| S-1 | Medium (data integrity) | **The test suite wrote into the live operational log.** `test_cli_prints_entries` ran `nexus.cli.main` without `NEXUS_DATA_DIR`, so `configure_logging` pointed a root file handler at `data/logs/nexus.jsonl`. The handler stayed for the rest of the session: 343 test log lines landed there in one run at 14:45 IST (fake approvals, "Disk full", made-up repositories). | Not reachable by an attacker. Operational evidence read from that log could be mixed with test events. | `tests/conftest.py` `_no_writes_to_the_real_log`: every test gets the root logger back as it was, and fails if it aims a file handler inside `data/`. The CLI test now uses a `tmp_path` data directory. | The guard itself: it failed the old test as expected. A full run left the log at 232,267 bytes before and after. | Test lines already in the file stay there (it was not edited). They name made-up repositories such as `habit-forge` and `o/r`. |
| S-2 | Medium (repository safety) | **A `create_repo` approval pinned only the repository name.** The 9 starter files were rendered when the approval was carried out, so a template change between approval and execution would publish content the owner never reviewed. | Needs a NEXUS code change in between, which is trusted code; low likelihood. The impact is content in the owner's GitHub account that they didn't approve. | `request_creation` stores each file's path, size and SHA-256, plus a `manifest_sha256`. `create_project` recomputes it **before any GitHub request** and refuses with `PolicyViolation` on a mismatch. The idea stays `proposed`. The audit entry `project.created` records the published hash. | `test_approval_pins_the_starter_files_and_changed_content_is_refused` (0 GitHub writes on mismatch) | Approval #3 was requested before this change and carries no hash: its expected hash is in [FINAL_COMPLETION_REPORT §F](FINAL_COMPLETION_REPORT.md). Compare it with the audit entry after execution. |
| S-3 | Low (notification reliability) | **Permanent SMTP rejections were retried.** A 5xx refusal (sender 553, recipient 550, size 552) was treated as temporary and retried 5 times. Separately, a Telegram 200 reply without `ok`/`message_id` counted as sent. | No security impact. Pointless retries; a send that Telegram did not actually accept was shown as `sent`. | 5xx is permanent and 4xx temporary. All-recipients-refused is classified by its codes. Telegram must return a `message_id`. Each successful delivery stores a **receipt** (new nullable column `notification_deliveries.receipt`). | `test_smtp_failures_are_classified` (8 cases), `test_telegram_failures_are_classified` (5 cases), receipt asserted for both channels. Error texts are checked to contain no password, token or address. | A receipt proves hand-over to the provider, not inbox delivery ([NOTIFICATIONS §4](NOTIFICATIONS.md)). |
| S-4 | Medium (scheduler reliability) | **The sign-in health check left no trace when Windows stopped it.** After the real restart on 2026-12-07 it ended with 0xC000013A and wrote nothing. The Task Scheduler history log is off on this PC. | Not exploitable. A missed alert after a restart would go unnoticed. | `run_nexus_task.ps1` writes JSON `start` and `end` lines (with the exit code) around the command. | `test_wrapper_leaves_a_trace_when_windows_stops_the_run`, plus a manual run in a scratch folder (exit code passed through). | Root cause not found; see [REAL_REBOOT_VERIFICATION](operations/REAL_REBOOT_VERIFICATION.md). |

## Findings reviewed and accepted

| Finding | Where | Assessment |
|---|---|---|
| bandit B108 `/tmp` ×3 | `execution/sandbox.py:117,157` | The paths are inside the container: a private, size-limited, `nosuid` tmpfs. They are never host paths. |
| bandit B104 bind-all | `intelligence/secrets_scan.py:65` | `0.0.0.0` is a member of a set of host names to **match** in scanned config text; nothing binds to it. Already marked `noqa: S104`. |
| bandit Low ×16 | `subprocess` use (B404/B603), the env-var name `NEXUS_TELEGRAM_BOT_TOKEN` (B105) | Commands are argument lists with no shell and no user-controlled executable. B105 matched a variable *name*. |
| gitleaks aws-access-token | `tests/unit/test_memory.py:114` | The synthetic AWS-style test key (a made-up `AKIA…` value) proves the memory store refuses secrets. |
| gitleaks aws-access-token | `docs/SECURITY_AUDIT.md:58` at `eae7559` | This document quoted the same synthetic key. The literal was removed afterwards; the old commit's fingerprint is in `.gitleaksignore`. |
| gitleaks generic-api-key ×2 | `.env.example:19,21` (initial commit) | The rule's match runs from an empty `GROQ_API_KEY_0n=` into the next line's variable name. No key line in the file's history has ever had a value. |
| gitleaks generic-api-key | `data/database` (WAL page) | A bandit finding row's dedup fingerprint `backend/tests/test_api.py=<hash>` from a scanned repository. Not a credential. |

## Residual risks and owner decisions

- **Autonomy configuration.** `nexus doctor` reports global limit 5 (full) and 0 repositories in
  the write scope. These are the documented defaults. Real repositories without a policy run at
  `NEXUS_AUTONOMY_DEFAULT_MODE` 2 (analyse only). Even inside the write scope, a merge into a real
  repository always needs a person (hard rule, [AUTONOMY §2](AUTONOMY.md)). Only the private
  fixture is repaired and merged unattended. Raising a repository's mode is an owner decision and
  is audited.
- **Local API.** It binds to `127.0.0.1` by default (`NEXUS_API_HOST`). CORS allows only the
  local dashboard origins. Reads are not token-gated: anything running as the same user on this
  machine can read findings. Exposing the API on a LAN needs a reverse proxy with TLS and auth
  ([DEPLOYMENT.md](DEPLOYMENT.md)).
- **Dashboard headers.** `nosniff`, `no-referrer` and `X-Frame-Options: DENY` are set. A strict
  Content-Security-Policy is not set yet, because the 3D scene and Next.js inline runtime need a
  nonce-based policy. Tracked as a follow-up.
- **Secret scanning in CI.** gitleaks is run locally, not in CI. Adding it means a new
  third-party action, so it waits for the owner's approval.
- **Network during two install steps.** `python-deps` (`pip install .` runs the project's build
  backend) and `prisma-generate` (runs the Prisma CLI from dependencies) execute repository or
  dependency code **with network access**. They run as non-root, with no secrets, no host mounts
  and a time limit, but a malicious repository could reach the internet from them
  ([DOCKER_SANDBOX §5](DOCKER_SANDBOX.md#5-known-limits)). The scanned repositories are the
  owner's own. Moving these steps offline needs pre-fetched wheels and engines; not done yet.
- **Docker Desktop.** The sandbox trusts the local Docker daemon. A compromised daemon or image
  registry is out of scope. Images are the official `node`/`python` images, pulled by tag.
- **Findings in other repositories.** The fleet scan reports critical issues (for example leaked
  credentials) in several of the owner's repositories. These are **their** findings, recorded
  in [FLEET_FINDINGS.md](FLEET_FINDINGS.md). They are not NEXUS vulnerabilities, and NEXUS does
  not modify those repositories without approval.

## Re-running the audit

```powershell
uv export --no-hashes --no-dev --format requirements-txt > $env:TEMP\req.txt; uvx pip-audit -r $env:TEMP\req.txt
```
```powershell
uvx bandit -q -r backend/nexus -ll
```
```powershell
cd apps/dashboard; npm audit; cd ../..
```
```powershell
uvx zizmor .github/workflows/
```
```powershell
gitleaks git . --redact
```
```powershell
gitleaks dir data/logs --redact
```
