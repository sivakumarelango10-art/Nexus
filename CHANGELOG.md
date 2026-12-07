# Changelog

All notable changes to NEXUS AI. Dates are commit dates (UTC).

## Unreleased: unattended cycle (2026-12-07)

Found by the first real scheduled run (2026-12-07 08:34 local, a catch-up of the 02:00 slot
once the PC was on mains power): Docker Desktop was not running, 26 of the 34 fleet rescans were
stored as failed scans inside succeeded jobs, and the cycle reported "39 succeeded, 0 failed".

### Added
- The cycle checks the Docker engine before the worker starts and, unless
  `NEXUS_DOCKER_AUTOSTART=false`, starts the owner's Docker Desktop and waits for it
  (`NEXUS_DOCKER_START_WAIT_S`, 240 s). If Docker stays down it sends one
  "Docker is not running: scans postponed" alert (`sandbox_unavailable`).
- `scripts/windows/run_nexus_task.ps1`: the scheduled tasks run NEXUS through it, so the log
  stays UTF-8 and the task's Last Run Result is the NEXUS exit code.
  `scripts/windows/update_task_action.ps1` changes only the tasks' command, never their
  triggers or power conditions.

- `nexus doctor [--json] [--no-probe]` and `GET /api/diagnostics[?probe=true]`: one read-only
  report (ok / warn / fail with a hint) over the database and audit chain, backups, the
  scheduler (last cycle, the Windows task's last result and next run, mains power), the job
  queue (postponed work, expired leases), Docker and the dependency cache, local and cloud AI,
  fleet coverage, agents and pending approvals, memory, notification delivery, safety switches
  and disk space. Exit code 1 when any section fails.
- Shared dependency cache (`execution/depcache.py`, `nexus cache status|prune|clear`): one
  versioned Docker volume per ecosystem (npm, pnpm, and pip for NEXUS's own scanner tools),
  mounted only into install steps in which no repository code runs (lockfile installs with
  `--ignore-scripts`; never with a project `.npmrc`, `.pnpmfile` or pnpm config dependencies;
  never during tests, lint or builds). Hits and misses are keyed by the lockfile; an integrity
  error wipes that ecosystem and reruns the step uncached; `NEXUS_DEP_CACHE_MAX_MB` (10 GB)
  bounds the size; `NEXUS_DEP_CACHE=false` turns it off. Live: an identical npm install went
  from 12.1 s (miss) to 5.4 s (hit); a changed lockfile was a new key (miss).
- AI routing: a circuit breaker per quota group for outages (timeouts, network errors, 5xx):
  open after `NEXUS_AI_BREAKER_THRESHOLD` (3) consecutive failures for
  `NEXUS_AI_BREAKER_COOLDOWN_S` (120 s, doubling on each reopening, at most 15 min), then one
  trial request. A 429 without `Retry-After` backs off 60 s, 120 s, … 15 min (it used to be a
  flat 60 s). `nexus ai status` and `/api/ai/status` show each provider's breaker.
- Local model limits for a 4 GB GPU: `NEXUS_OLLAMA_MAX_PARALLEL` (1) requests at a time per
  Ollama server, queued in NEXUS so the HTTP timeout measures generation only;
  `NEXUS_OLLAMA_NUM_CTX` (8192, clamped to 2048–32768).

### Security
- A repository could ship its own `.nexus/` directory, which the sandbox copy kept: a planted
  `.nexus/venv/.../sitecustomize.py` would have run inside NEXUS's scanner-tool install. The
  copy now discards it. The tool install also runs from `/tmp` with `python -I`, so a
  repository file such as `venv.py` cannot shadow the standard library.

### Fixed
- `qwen3` printed its `<think>` reasoning into answers even with `think: false`; the Ollama
  adapter now returns only the answer (a reply cut off inside the reasoning is empty, so the
  router falls back).
- `nexus ai ask` crashed with a traceback when no provider could serve a request, and the error
  said "tried: none" when model discovery had failed; it now names each provider's reason and
  exits 1.
- A scan that cannot run because Docker is down is postponed (`JobQueue.defer`: no attempt
  spent, no scan record written) instead of being stored as a failed scan.
- The cycle summary and its notification count scan outcomes (`scans_failed`, …) and postponed
  jobs separately from job outcomes; exit code 2 means "finished with work postponed".
- The scheduled task reported Last Run Result 1 for a successful cycle: Windows PowerShell 5.1
  turned the program's stderr into `NativeCommandError` records, and `*>>` wrote the log as
  UTF-16.
- Project ideas named with typographic dashes (`api‑watchdog`, U+2011) were rejected; such
  dashes are now folded to `-` before the name rules apply.

## Unreleased: approval pipeline under failure (2026-12-07)

### Added
- Before anything is written, a stored patch is checked against the diff that was verified and
  approved: the diff is rebuilt from the base commit's files and must match, and so must its hash.
- Publishing resumes after a worker stopped mid-way: the job's half-made `nexus/` branch is
  recreated, never adopted (`repair.resumed`).
- Repairs cut off while generating or verifying are recovered at worker start (6 h idle, not
  while a repair goal for the repository runs): the finding reopens (`repair.interrupted`).
- Ten failure scenarios tested end to end (`tests/unit/test_approval_failures.py`); documented
  in `docs/AUTONOMY.md` §4.

### Fixed
- A GitHub rate limit during a write was treated as a failed repair and used up the approval.
  The writer now raises `RateLimitExhausted`; the job and approval keep their state and the
  next cycle carries the action out.

## Unreleased: fleet (2026-12-07)

### Added
- Fleet scan state for every repository (`nexus fleet [--refresh]`, `GET /api/fleet`): fresh, partial,
  empty, failed, legacy, outdated, running, never; `--refresh` queues scans for the stale ones.
- `docs/FLEET_FINDINGS.md`: evidence and repair proposals for the Qraftly, Theervu AI and Storeside
  findings (no repository modified).

### Fixed
- A Neon `npg_` prefix before a placeholder password is a placeholder (Qraftly false positive).
- A typescript-eslint "file not found in any of the provided project(s)" parse error is a low
  `outside-tsconfig` lint finding, not high/confirmed broken code (Storeside).

## Unreleased: long-term memory (2026-12-07)

### Added
- Long-term memory (`backend/nexus/memory/`, `docs/MEMORY.md`): repository architectures,
  verified bugs, successful and failed fixes, technology decisions, user-approved instructions,
  agent execution history and repository policies, in `memory_entries` (additive).
- Local embeddings through Ollama `nomic-embed-text` (no paid service); lexical fallback and
  `reindex` when Ollama is down.
- Ranked recall with explained scores (similarity, recency, scope, kind), provenance and
  timestamps, exact and near-duplicate folding, single-valued facts that supersede, audited
  corrections and deletions, secret refusal, per-repository scoping.
- Agents use it: research briefs recall it, the developer is told which earlier fixes for the
  same finding failed, documentation records what each goal established.
- CLI `nexus memory …`, API `/api/memory*`, dashboard page **Memory**.

### Fixed
- `nexus findings` crashed on Windows when piped and a finding contained a character outside
  cp1252 (`❯` from vitest); CLI output now never fails on encoding.
- Colour escape codes from tool output were stored in finding messages; they are stripped.

## Unreleased: multi-agent orchestration (2026-12-07)

### Added
- Ten agents (manager, research, repository analyst, architect, security, developer, tester,
  independent reviewer, DevOps, documentation), each doing real work through existing services
  (`backend/nexus/agents/`, `docs/MULTI_AGENT.md`).
- Goals `repo_review` and `repair`, planned into tasks with dependencies. The manager replans a
  repair after a failed verification (2 attempts) with the tester's findings as feedback.
- Agent runtime: real parallel tasks (`NEXUS_AGENT_CONCURRENCY`, per-role limits), leases with
  compare-and-set claims, exclusive locks on shared clones (also respected by the job queue),
  heartbeats, durable checkpoints, retries with backoff, timeouts, cancellation, per-goal AI-call
  budgets and deadlines, crash recovery and audit records for every task transition.
- Typed inter-agent messages (Pydantic, `extra="forbid"`) with per-goal de-duplication.
- Tables `agent_goals`, `agent_tasks`, `agent_messages`, `agent_locks` (additive upgrade).
- CLI `nexus agents {roles,review,repair,run,status,show,cancel}`; API `/api/agents*`; dashboard
  page **Agents** (live roles, goal tasks and messages, start and cancel).

### Changed
- `repair_finding` is split into agent-sized steps (`develop_patch`, `materialize`,
  `verify_patch`, `record_proposal`, `route_proposal`…) and still composes them unchanged.
- The daily cycle starts `repair` goals (run by one `agents` job) instead of single repair jobs.

## Unreleased: autonomy modes (2026-12-06)

### Added
- Autonomy modes 1–5 (observe, analyze, assist, controlled, full) with a global limit, a default
  mode for repositories, per-repository policies and per-operation overrides that can only
  tighten; hard rules no setting can loosen (`docs/AUTONOMY.md`).
- Repository policy limits: auto-repair categories, risk ceiling, files/lines per change, PRs per
  day, rollback (`delete_branch` / `keep_branch`).
- Approval workflow (`open_pr`, `merge`, `create_repo`) pinned to the diff hash, head SHA or
  repository name; checked again by the GitHub writer before any request; expiry, no duplicate
  requests, rejected fixes not re-proposed for 30 days.
- Kill switch: emergency stop + global mode 1 + cancel queued + cancel running.
- CLI `nexus autonomy …`, `nexus approvals …`; API `/api/autonomy*`, `/api/approvals*`;
  dashboard page **Autonomy & approvals** with a pending-approval badge.

### Changed
- Repairs run where the policy allows patch preparation (not only in the write scope); a verified
  patch for a repository without write authorisation stays a local proposal.
- High-risk patches are verified and then wait for approval (critical stays blocked).
- The project creator asks for approval before creating a repository.
- `NEXUS_AUTO_MERGE=false` now means "merges need approval" rather than "never merge".

### Fixed
- An approval requested only because of the repository's mode no longer reports an empty reason
  ("approval #N requested: "); found in the first real-GitHub approval run on the fixture.

### Verified
- First approved action on real GitHub: the private fixture at repository mode 3 opened PR #2 and
  merged it (`d2bea17`) only after two approvals given from the Autonomy page.

## Unreleased: master audit (2026-12-06)

### Added
- Explicit scan coverage model: result (`clean`/`findings`/`partial`/`empty`/`failed`), coverage,
  confidence, per-category check states, failed prerequisites; live scan phases.
- Health cap for incomplete scans (never 100; unscored below 50 % coverage);
  `nexus scan --reassess` for scans stored before the model existed.
- Secret-finding evidence (path context, key-material and local-host checks) and human triage
  (`false_positive` / `accepted_risk`, reason required, audited, persistent, unscored): CLI
  `nexus findings --triage`, API `POST /api/findings/{id}/triage`.
- Job lease heartbeat, per-job cancel for queued jobs, recovery of scans cut off by a stopped worker.
- Backup restore drill: `nexus backup --verify-restore`.
- Size-based rotation of redirected logs (`data/logs/*.log`) at the start of each daily cycle.
- Dashboard: scan verdict, coverage, confidence and checks per category on the Repositories page;
  finding evidence; an incomplete scan never says "no findings" without saying it was incomplete.
- Docs: `MASTER_SYSTEM_AUDIT.md`, `PRODUCTION_READINESS.md`, `IMPLEMENTATION_TRACKER.md`,
  `REPOSITORY_SCANNING.md`, this changelog.
- Cooperative cancel for running scans: `nexus jobs --cancel ID`, `POST /api/jobs/{id}/cancel`.
- Dashboard finding triage form (false positive / accepted risk, reason required).

### Changed
- AI router: a 429 now pauses the whole provider by default (`NEXUS_AI_QUOTA_SCOPE=provider`)
  instead of failing over to the provider's next project/account. `group` is an explicit opt-in.
- npm/pnpm installs use a 600 s fetch timeout with retries, set through `pnpm_config_*` /
  `npm_config_*` environment variables so every pnpm generation (9–12) accepts them; install
  failures caused by the network are recorded as `dependency-install-network` (environment) with
  the real error as evidence.
- pnpm/yarn/npm workspace members are installed by the root install, not one by one.
- All setup steps (installs, Prisma generation) run before any check; Prisma CLI/client major
  mismatches are reported as findings and Prisma 8 (no `generate`) is handled.

## 2026-12-06
- `13e372b` fix(scanner): pnpm/yarn installs never ran; empty repos reported as failed
- `f424422` feat: dashboard missed-run recovery, Telegram chat finder, wake-to-run task
- `b99a26b` feat(ops): missed-cycle recovery safeguards and safe Windows startup (Antigravity)
- `3c69dfc` test: desktop-toast assertion is Windows-only
- `fdb9736` feat: failure notifications, tracked cycle runs and missed-run detection

## Earlier
- `150f1cd` fix(security): close local CSRF/DNS-rebinding paths; harden backups
- `d4e5c74` feat: rotated database backups at the start of every daily cycle
- `76c1ae6` fix(scanner): remove false positives found by the JS pilot scans
- `d82ef8c` feat: Phase 8 command center, Phase 10 E2E, ops docs
- `38695cd` feat: Phases 4–7 and 9: writer, repair pipeline, merge gate, project creator, job queue
- `3f27da0` feat: Phase 2 sandboxed scanning, Phase 3 AI router, policy and risk layer
- `10c947d` feat: Phase 1 read-only GitHub inventory with SQLite and audit chain
