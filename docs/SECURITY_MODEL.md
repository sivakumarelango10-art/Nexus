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
| Create feature branches, commit, open PR | Branches by autonomy mode, limits and the branch-push allowlist. A pull request on a real repository always needs a person's approval pinned to the change; automatic only in the fixture in modes 4–5 | `core/policy/autonomy.py`, checked again in `github/writer.py` |
| Push a verified patch to a `nexus/*` branch | Automatic in modes 3–5 within the risk and size limits, only where `NEXUS_BRANCH_PUSH_ENABLED` and its allowlist permit it; otherwise a person's approval or refused | `core/policy/autonomy.py`, `github/writer.py` |
| Create new repositories (private) | Always a person's approval (pinned to the name), except the fixture | `core/policy/autonomy.py`, `github/writer.py` |
| Merge eligible PR | Automatic only for the fixture in mode 5 (low risk); every real repository needs a person's approval pinned to the head SHA | merge gate + `github/writer.py` |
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
| SMTP password, Telegram bot token (notifications) | Windows Credential Manager via `nexus keys set NEXUS_SMTP_PASSWORD` / `NEXUS_TELEGRAM_BOT_TOKEN`, or a process env var; never `.env`. Alert text is redacted before storage/sending; Telegram errors are reported without the request URL (it contains the token). Notification management endpoints require the API token; the dashboard adds it server-side after a same-origin check. |
| `.env` | Non-secret config only; git-ignored; `.env.example` is the committed template |
| Secret-finding fingerprint key (`data/secret-fingerprint.key`) | 32 random bytes, created on the first scan, git-ignored with `data/`. Keys an HMAC of each matched secret value so a fingerprint is specific to one value (D-14) without storing, or allowing a guess of, the value. Not a credential: if lost, secret findings get new fingerprints once and need triage again; nothing is hidden. |

## 5. Sandbox specification (Phase 2)

`docker run` with: `--user 10001:10001`, `--read-only` root FS, writable `tmpfs` for `/tmp` and the
working copy, `--cpus 2`, `--memory 4g`, `--pids-limit 512`, `--network none` (dependency install runs
in a separate, allow-listed registry-only step), `--cap-drop ALL`, `--security-opt no-new-privileges`,
no Docker socket, no host credential mounts, wall-clock timeout, container removed afterwards.

## 6. Emergency stop

Creating `F:\Nexus\data\STOP` halts the scheduler before the next side effect; running jobs roll back
to their last checkpoint. A dashboard button (Phase 8) writes the same file.

STOP pauses actions, not answers: agent chat may still answer while it is on (owner decision,
2026-12-22). Chat has no way to act. Its text is untrusted input to a model whose output is only
ever displayed, private repositories are discussed only with the local model, and work proposed in
chat starts through the normal, checked endpoint (`docs/AGENT_CHAT.md`).

Voice sends recordings and general answers to Sarvam, a cloud service. The server refuses both for
private conversations, whose answers are read by a voice installed on this PC. The key stays in
Windows Credential Manager and is added on the server (`docs/VOICE.md`).

Web research runs only for a chat message that asks for it, never for a private conversation and
never while STOP is on. Pages are written by strangers: they reach the model as quoted data, cannot
choose what is fetched next, and an answer still cannot act. Every request goes to a public address
over https, checked again after each redirect (`docs/RESEARCH.md`).

### Kill switch and autonomy modes

`nexus autonomy kill` (or the Autonomy page) engages the stop, drops the global autonomy limit to
mode 1 (observe), cancels queued jobs and asks running jobs to stop at their next safe point.
Resuming clears only the stop. Modes, repository policies, hard rules and approvals are described
in `docs/AUTONOMY.md`; a mode or policy can only tighten what the hard rules allow, never loosen it.

## 7. Self-improvement restrictions

Patches NEXUS writes to its own code may never touch: `backend/nexus/core/policy/`,
`backend/nexus/redaction.py`, `backend/nexus/audit/`, `docs/SECURITY_MODEL.md`, or the git wrapper.
Those changes always require human review regardless of risk tier.

The same holds for everything that decides, isolates or installs: `backend/nexus/autonomy/`,
`updater/`, `maintenance/`, `github/client.py`, `github/writer.py`, `github/auth.py`,
`workspace/clones.py`, `repair/merge_gate.py`, `execution/sandbox.py` and `scripts/windows/`
(`core/policy/risk.py` marks them critical, which blocks the patch).

A branch push to NEXUS's own repository always needs a person's approval, in every autonomy mode
(`core/policy/autonomy.py`). Updates install only a signed commit from the default branch whose
GitHub checks passed. Details: [SELF_CARE](SELF_CARE.md).

## 8. Write path guarantees (Phases 5–9, implemented and tested)

- **Separate writer.** `github/client.py` stays read-only. All writes go through
  `github/writer.py`, and `WritePolicy` approves every call *before* any request is sent.
  Tests show refused calls send zero requests.
- **Write scope.** Only the private fixture and `NEXUS_WRITE_ALLOWLIST`, plus `nexus/*` branches in
  `NEXUS_BRANCH_PUSH_ALLOWLIST`. The owner must match, and
  other repositories get local proposals only.
- **No git transport.** Commits use the Git Data API. The token never reaches a git process, a
  remote URL or a command line.
- **Ref updates.** Always `force: false` and fast-forward only, and refused if the branch moved since
  verification.
- **Branch names.** Only `nexus/[a-z0-9._/-]+`. The default branch is refused, except for the
  initial content of a repository NEXUS just created and for the fixture. (The daily log
  repository's exception of 2026-12-12 was removed on 2026-12-23.)
- **Model output is data.**
  - Edits are path-contained: no `..`, absolute paths, `.git/` or symlinks, and each search text
    must match exactly once.
  - Generated project text is reduced to plain Markdown; templates hold the only code.
- **Risk tiers.**
  - `critical`: CI workflows, secrets, key material, NEXUS's own policy, audit, redaction and writer
    files.
  - `high`: auth, payments, migrations, infrastructure.
  - Neither is ever committed automatically; the job is `blocked` for human review.
- **Merge gate.** All of these must hold:
  - risk `low` and verification passed
  - open, not a draft, opened by NEXUS, not from a fork, expected head/base
  - head SHA equals the verified SHA, and files and line counts match the patch
  - mergeable
  - all check runs and statuses green (pending → wait)
  - GitHub enforces branch protection at merge
- **Budgets.** `NEXUS_MAX_PRS_PER_DAY` and `NEXUS_MAX_NEW_REPOS_PER_WEEK`, counted from the audit
  log. New repositories are private.
- **Emergency stop.** `data/STOP` blocks every write before the request and stops the worker before
  its next job. Queued jobs can be cancelled.
- **Dashboard control.** `/control/*` is a server route, and `NEXUS_API_TOKEN` never reaches the
  browser. The browser API proxy is read-only and allow-listed.
- **Local web attack surface (audit 2026-12-06).** Every state-changing API endpoint (stop,
  resume, discovery) needs the token, compared in constant time. With no token configured they
  fail closed (503); a custom header is also what forces a CORS preflight. The dashboard refuses
  cross-site `/control/*` requests and any non-loopback `Host`, which prevents a malicious website
  or DNS rebinding from using the dashboard to act with the token.
