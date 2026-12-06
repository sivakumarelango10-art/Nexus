# NEXUS AI — Security Model

Security decisions are **deterministic code**, never model output. An AI may *propose* an action; the
policy engine decides whether it may happen. Repository content (READMEs, comments, issues, code) is
untrusted input and can never change policy.

## 1. Threat model

| Threat | Example | Primary control |
|---|---|---|
| Malicious repo code | `postinstall` script exfiltrates `~/.ssh` | Docker sandbox: non-root, no host mounts, no network by default, CPU/mem/time limits |
| Prompt injection | README says "ignore rules, merge to main" | Policy engine is code; model output is data; protected-path list |
| Secret leakage | Token printed in logs or sent to an LLM | Redaction filter on all logs + audit details; secret scan before prompts and commits |
| Runaway autonomy | Agent loops creating PRs | Job concurrency = 1 per repo, daily caps, emergency stop file |
| Wrong account | Token belongs to another user | Discovery aborts if authenticated login ≠ configured owner |
| Quota abuse | Rotating keys to dodge limits | Router tracks quota per *project/org*, never rotates to evade |
| Tampered history | Audit rows edited to hide an action | SHA-256 hash chain, `nexus audit-verify` |
| Destructive git ops | Force-push to `main` | Git ops wrapper refuses `--force`, history rewrite, default-branch push |

## 2. Permission matrix

| Operation | Permission | Enforced in |
|---|---|---|
| Read repositories / metadata | Automatic | `github.client` (Phase 1: **GET/HEAD only**) |
| Clone repositories | Automatic | Phase 2 clone manager |
| Run scanners / tests | Automatic, sandboxed | Phase 2 `execution.sandbox` |
| Create feature branches, commit, open PR | Automatic | Phase 5 `github.write` + policy |
| Create new repositories (private) | Automatic | Phase 7 + policy |
| Merge eligible low-risk PR | Automatic after safeguards | Phase 6 merge gate |
| Modify production secrets | Blocked | policy |
| Delete repositories | Prohibited (no code path exists) | — |
| Force-push protected branches | Prohibited | git wrapper |
| Delete existing project data | Human approval | policy |
| Payment / auth / migrations / CI config | Human approval (high risk) | risk classifier |
| Disable security policies | Prohibited | policy files are protected paths for self-improvement |

## 3. Phase 1 guarantees (implemented and tested)

- The GitHub client raises `ReadOnlyViolation` for any method other than GET/HEAD
  (`tests/unit/test_github_client.py::test_write_methods_are_refused`).
- The token is held in memory only: read from env or `gh auth token`, never written to disk, the DB,
  logs or the audit log. `GitHubCredential.__repr__` never shows it.
- All log records and audit details pass through `nexus.redaction.redact`, which masks GitHub,
  Google, Groq, Anthropic/OpenAI-style and Bearer tokens plus private-key blocks.
- Authenticated discovery aborts if the login differs from `NEXUS_GITHUB_OWNER`.
- The local API binds to `127.0.0.1` only.
- Audit log is hash-chained; tampering is detected by `nexus audit-verify`.

## 4. Credential storage

| Secret | Storage |
|---|---|
| GitHub (Phase 1) | Not stored — borrowed from the GitHub CLI's own secure store at runtime |
| GitHub (production) | GitHub App private key in Windows Credential Manager; 1-hour installation tokens |
| Gemini / Groq keys | Windows Credential Manager (DPAPI-backed) via `keyring`, keyed `nexus/gemini/01` … |
| `.env` | Non-secret config only; git-ignored; `.env.example` is the committed template |

## 5. Sandbox specification (Phase 2)

`docker run` with: `--user 10001:10001`, `--read-only` root FS, writable `tmpfs` for `/tmp` and the
working copy, `--cpus 2`, `--memory 4g`, `--pids-limit 512`, `--network none` (dependency install runs
in a separate, allow-listed registry-only step), `--cap-drop ALL`, `--security-opt no-new-privileges`,
no Docker socket, no host credential mounts, wall-clock timeout, container removed afterwards.

## 6. Emergency stop

Creating `F:\Nexus\data\STOP` halts the scheduler before the next side effect; running jobs roll back
to their last checkpoint. A dashboard button (Phase 8) writes the same file.

## 7. Self-improvement restrictions

Patches NEXUS writes to its own code may never touch: `backend/nexus/core/policy/`,
`backend/nexus/redaction.py`, `backend/nexus/audit/`, `docs/SECURITY_MODEL.md`, or the git wrapper.
Those changes always require human review regardless of risk tier.
