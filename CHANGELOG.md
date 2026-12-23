# Changelog

All notable changes to NEXUS AI. Dates are commit dates (UTC). A readable summary for each
release is in [docs/RELEASE_NOTES.md](docs/RELEASE_NOTES.md).

## Unreleased: safer update checks and recovery (2026-12-23)

- An update is ready only when every check that the branch requires on GitHub has passed. Before,
  one early check could be enough in the moments after a merge.
- After a power cut during an update, NEXUS no longer mistakes another program for the updater,
  and its marker and journal files are never left half-written. Both could keep it from starting.

## Unreleased: autonomy modes described correctly (2026-12-23)

- The docs and the description of mode 4 said that NEXUS opens pull requests on real repositories
  by itself in modes 4 and 5. It never does: that always waits for a person. Only text changed.

## Unreleased: daily check, monitoring and offline work (2026-12-23)

- One time-based schedule: the daily cycle at **12:10 AM IST**. The hourly health check is gone;
  sign-in, wake and the running API cover restarts and catch-ups.
- New **daily contribution check** with a record per day (`nexus contribution`,
  `GET /api/contributions`). The evening guard that committed a log file only to have a commit was
  removed, with its exception in the GitHub writer.
- New **monitoring** between the checks: allowed repositories are scanned again after 6 hours,
  changed ones first, and found problems start a repair where the mode allows it.
- New **offline work**: the local model answers after one failed cloud call, scans and fixes use
  the local copy, and verified fixes are pushed once the PC is online again.
- A cloud provider without credit is asked once an hour instead of on every request.

## Unreleased: license, README and policies (2026-12-23)

- NEXUS is released under the **MIT License**. New `SECURITY.md` and `CONTRIBUTING.md`; the README
  is rewritten and explains the autonomy modes, approvals, the daily check and offline work.
- The weekly GitHub Actions run of `public-snapshot` is gone; it can still be started by hand.
- Fixed: a database address with escaped characters created a stray `C%3A` folder.

## Unreleased: white and black dashboard (2026-12-23)

- New look on every page: white paper, black ink. Green, amber and red appear only for status:
  passed, waiting for someone, failed or stopped. The 3D command centre is the one black area.
- All text meets WCAG AA contrast (4.5:1), and input and button borders 3:1.
- The nightly cycle card shows today's GitHub contribution and why there is none yet.
- Fixed: station names under the chips in the 2D view, cramped rows in the mode table, "updated
  in 1 s" when the server clock is ahead, and texts that still named 2:00 AM.

## Unreleased: approvals you can answer (2026-12-23)

- Fixed: a request nobody answered within 7 days stayed "pending" for good, and Approve always
  failed. It now counts as expired at once, and NEXUS can ask again. Expired requests for a new
  repository have an **Ask me again** button.
- Fixed: approving during an emergency stop marked the request approved without queuing it, so it
  never ran. Approve now waits until the stop is cleared; rejecting always works.
- Approve and Reject no longer need a typed reason on the dashboard. Each request says what
  approving does and until when it can be answered. The mode table explains every mode.
- Fixed: following a menu link to the Repositories page you are on left the old filter active; a
  malformed `?repo=` address crashed the page.
- Logs and memory also mask Sarvam-style keys (`sk_…`).

## Unreleased: updates and self-repair (2026-12-23)

- New page **Updates & self-repair**: NEXUS tests a newer version of itself in a separate copy,
  installs it, and goes back by itself if anything fails ([SELF_CARE](docs/SELF_CARE.md)).
- NEXUS lists its own crashes and can prepare a fix. Nothing is pushed without your approval.
- By default it only checks after the nightly cycle and tells you. New settings
  `NEXUS_SELF_UPDATE`, `NEXUS_SELF_REPAIR`, `NEXUS_SELF_REPO`; new commands `nexus update` and
  `nexus problems`.
- Stricter: NEXUS may no longer patch its approval, updater, sandbox, clone or Windows script code,
  and a push to its own repository always needs approval.
- API crashes and failed jobs are now logged with their traceback.

## Unreleased: web research in chat (2026-12-22)

- Tick **Search the web**, or write "search the web for …": the answer cites numbered sources you
  can open, with the text NEXUS read ([RESEARCH](docs/RESEARCH.md)).
- Works without a key for packages (PyPI, npm), security advisories (OSV) and pages you link.
  General search needs a free Tavily key: `uv run nexus keys set TAVILY_API_KEY`.
- Private conversations and emergency STOP keep the web off. New settings `NEXUS_RESEARCH` and
  `NEXUS_RESEARCH_DAILY_SEARCHES`.

## Unreleased: dashboard bug fixes (2026-12-22)

- Phones: every page is in one **Menu**, tables become cards, and list rows show their full text.
- "Needs attention" also lists waiting approvals and an active emergency stop. Numbers, categories,
  jobs and repairs on the Overview are links.
- Failed actions show the API's own reason on screen and keep what you typed. Panels that did not
  load say so instead of showing "off" or an endless placeholder.
- Autonomy: unsaved choices survive live updates; a repository's limits on files, lines and pull
  requests a day, and a note, can be edited.
- Repositories sort by column. The selected repository, repair or goal is in the address, so it
  survives a reload.
- Live updates: `/api/events` sends a `ping` about every 10 s, so the page notices a connection
  that hangs. Details: [UI_BUG_REGISTER](docs/UI_BUG_REGISTER.md).

## Unreleased: voice (2026-12-22)

- Speak a chat message (Sarvam speech to text) and have answers read aloud. Your words land in the
  message box to check; nothing is sent by itself ([VOICE](docs/VOICE.md)).
- Private conversations are never sent to Sarvam: the microphone is off there, and a Windows voice
  reads the answers.
- New key name `SARVAM_API_KEY` for `nexus keys set`. Without a key, typing works as before.

## Unreleased: backend fixes (2026-12-22)

- Fixed: on Windows, checking whether a worker is still running could send it Ctrl+C. The check
  now only asks Windows for the process state.
- Fixed: `nexus doctor` and `/api/diagnostics` missed AI keys kept in Windows Credential Manager.
  They now count them per provider; the keys themselves are never shown.
- `NEXUS_CLOUD_AI_ALLOWED_REPOS` ignores letter case, as GitHub does. It allows no other repository.
- `scripts/gen_api_reference.py` no longer drops the full description of `/api/control/resume`; a
  test fails when `docs/API_REFERENCE.md` differs from what the script writes.

## Unreleased: agent chat (2026-12-22)

- New **Chat** page: ask the ten agents a question. NEXUS picks the agent and shows why, or you
  choose one; conversations are stored and can be deleted ([AGENT_CHAT](docs/AGENT_CHAT.md)).
- Chat only answers. A requested review or repair becomes a button that uses the normal, checked
  way to start work. Answers continue during emergency STOP; actions stay blocked.
- Anything about a private repository, and pasted code, is answered only by the local model.

## Unreleased: completion audit (2026-12-07)

### Added and fixed (2026-12-12)
- `nexus daily-commit --test`: proves the commit path on a day with commits; the report says it
  was a test. Real run 21:10 IST: `nexus-daily-log` created (private), log committed, email and
  Telegram delivered, counted as the owner's contribution.
- Fixed: the dashboard could stay down until the next sign-in (the owner saw Tailscale answer
  502 after the process that had started it ended). The hourly health check now restarts a
  stopped API or dashboard in its own process (`nexus.ops.services`).
- Public read-only status page on Cloudflare (free, stays up with the PC off): a static page
  plus a `snapshot.json`, deployed as a Worker with static assets (Cloudflare's current form of
  Pages) and refreshed hourly by the health check. Allowlist only; by default no
  private repository name and no free text from the database is published
  (`nexus snapshot export|publish`, `NEXUS_SNAPSHOT_*`, DEPLOYMENT §3).
- Remote access for the owner's own devices: Tailscale Serve publishes the dashboard on the
  tailnet over HTTPS (`https://<pc>.<tailnet>.ts.net`); the dashboard now reads
  `NEXUS_DASHBOARD_HOSTS` from the root `.env` as documented (DEPLOYMENT §3).
- Security: the production dashboard listened on every network, so a device on the same Wi-Fi
  could press dashboard buttons with a forged `Host: localhost`. It now binds `127.0.0.1` only.
- Daily GitHub commit guard (owner request): from 9:00 PM IST, if GitHub shows no commit from
  the owner that day, NEXUS commits the day's NEXUS report to its private `nexus-daily-log`
  repository and emails and Telegrams a detailed report. One commit per day, never backdated; a
  day that ends with the PC off is reported as missed. The writer may only add new
  `logs/YYYY-MM-DD.md` files there (`nexus daily-commit`, SCHEDULER_OPERATIONS §8).
- Fixed: *Acknowledge all* (and every dashboard action) was refused when the dashboard was
  opened through a local proxy on another port (e.g. `localhost:50954`): the proxy rewrote Host
  but kept the page's Origin. A loopback Origin is now accepted when the browser itself reports
  the request as same-origin. A refused action now says why instead of blaming the API.

### Verified (2026-12-09)
- Criterion 24 passed: after the owner's shutdown, the real sign-in at 09:33 IST ran the hidden
  health check to the end with exit 0. Operational acceptance is 49 / 49. No tag was created.
- Fixed (D-15): the catch-up's output overwrote the task wrapper's `end` line in
  `scheduler.log`, because Python's `"ab"` append is emulated per process and the child's
  inherited handle wrote at the old end of the file. The catch-up now writes to its own
  `scheduler-recovery.log`, opened in system-level append mode.

### Added (2026-12-09): the 2:00 AM IST cycle is never silently skipped
- A missed, failed or interrupted day is caught up automatically (`NEXUS_CYCLE_AUTO_RECOVER` now
  defaults to `true`): up to 3 attempts, 30 minutes apart, within 18 hours of 2:00 AM, never
  during an emergency stop or while a cycle runs, and only on mains power or 50 % battery and
  online. Each attempt is claimed atomically; a late Windows start of a completed day is skipped.
  Waiting, giving up and expiry each raise one alert. Real run: the PC was shut down over the
  2:00 AM slot of 2026-12-09; the 10:00 AM check started the catch-up, which succeeded (8/8 jobs).
- The health-check task now also runs hourly and on wake from sleep or hibernation
  (`health_check_triggers.ps1`, applied with `update_health_check_triggers.ps1` after a backup);
  the catch-up starts in its own process, outside the task's 10-minute limit. The daily cycle task
  is unchanged.
- All scheduling uses IST (UTC+05:30) whatever the PC's time zone; alerts and the dashboard show
  12-hour times (`nexus.timeutil`, `apps/dashboard/src/lib/time.ts`).
- Dashboard redesign: a live IST clock, a one-line system status, grouped navigation, and on the
  Overview a 24-hour day dial with the next run, the last run, the catch-up state and power and
  internet conditions, plus a *Needs attention* list. Every time shown is IST, 12-hour. All UI
  release gates pass (CLS 0, no overflow from 390 to 1920 px, WebGL loss, reduced motion, axe).

### Fixed (final pass)
- The sign-in health-check task now starts through `scripts/windows/run_hidden.vbs`. On Windows
  11 the task's `powershell.exe` was handed to Windows Terminal, which showed a window that could
  be closed, ending the check with 0xC000013A (real restarts of 2026-12-07 and 2026-12-08). The
  launcher starts it hidden and passes its exit code through (`conhost --headless` was rejected:
  it always returns 0). `update_task_action.ps1 -Only <task>` changes one task's action. The
  nightly cycle task is unchanged.
- D-14: a false-positive decision on a secret finding no longer hides a different secret added
  later to the same file under the same rule. Secret findings now carry a keyed digest of the
  matched value in their fingerprint (HMAC-SHA256 with a local key in `data/`; the value is
  never stored). Rows stored earlier keep their id and status; the same issue in a new scan
  keeps its *first seen* date, but an old blanket dismissal is not carried over and the finding
  says so.

### Added (final pass)
- `nexus notify setup`: guided, terminal-only set-up of email and Telegram. Secrets are typed
  hidden into Windows Credential Manager. Ends with a clearly marked TEST message whose arrival
  you confirm, and records the confirmation in the audit log.
- Test notifications from the CLI and dashboard are titled "NEXUS TEST notification".

### Fixed (evening pass: operational reliability)
- Scheduled-task wrapper (`run_nexus_task.ps1`), after the sign-in health check ended with
  0xC000013A on a real restart. It now records any console control event Windows sends
  (`signal` line), runs the command in its own hidden console so that event cannot cut it off,
  bounds the run (exit 124), allows one run per command (exit 3), writes the `end` line in a
  `finally` block, reports an earlier run that never finished, and reports a bad setup as
  exit 125. Each command's output goes to its own file (`scheduler-cycle.log`,
  `scheduler-health-check.log`): `cmd`'s `>>` kept `scheduler.log` locked for writing for a
  whole run, so other lines, including a parallel health check's, were silently lost.
- `nexus health-check` no longer prints all-zero counts with exit 0 when it could not check.
  It waits briefly for the database, then reports `not_ready` or `check_failed` with exit 5,
  never as corruption.
- Notifications: each delivery is claimed, sent and recorded as separate steps. A restart
  mid-pass no longer re-sends what was already sent in that pass, and an interrupted send still
  uses up an attempt. A second process delivering at the same moment skips rows that are already
  claimed, where before it waited 5 s on the database lock and then gave up without a word.
  Delivery is at least once.
- Dashboard: hovering a sent channel shows the provider's receipt.

### Fixed (afternoon pass, after a real Windows restart)
- The test suite no longer writes into the live `data/logs/nexus.jsonl`. A CLI test pointed the
  root log handler at the real data directory and kept it for the session. A conftest guard
  restores the root logger after every test, and fails a test that logs into `data/`.
- A `create_repo` approval now pins the exact starter files: each path's size and SHA-256, plus
  one `manifest_sha256`. Changed content is refused before any GitHub request, and the
  `project.created` audit entry records the published hash.
- Email: SMTP 5xx answers (refused sender or recipient, message too large) fail at once instead
  of being retried 5 times; 4xx answers are still retried. Telegram: a reply without a
  `message_id` is no longer counted as sent.
- Scanner: when the Python tool install fails, the test step is skipped instead of reporting
  "No module named pytest" as a failing test suite of the scanned repository. A step whose
  own tool is missing is recorded as not run. The tool install limit goes from 300 s to 600 s.
- Fleet: a completed scan records the commit it cloned, so a scan of a newer push than the last
  discovery is no longer shown as `outdated`.
- Scheduled-task wrapper: writes JSON `start`/`end` lines (with the exit code) to
  `scheduler.log`, so a run that Windows stops still leaves a trace.

### Added
- `notification_deliveries.receipt`: what the provider confirmed for each sent alert (SMTP
  acceptance, Telegram `message_id`, desktop toast shown). `nexus notify test` prints it.
- docs/operations: `REAL_REBOOT_VERIFICATION.md`, `CYCLE_2026-12-08_REPORT.md`,
  `RELEASE_EVIDENCE.md`; `docs/FINAL_MISSION_PROGRESS.md` (progress log and defect register).
- `nexus notify check` and a `nexus doctor` warning: email and Telegram configuration is
  validated (half-configured channel, token without chat id and the reverse, malformed address
  or chat id, unknown minimum severity) without printing any value. Tests never read the
  owner's Credential Manager.
- Notifications for repair outcomes: `repair_failed` (a fix that failed or was rolled back),
  `pr_opened` and `pr_merged`, raised wherever the outcome happens (worker, agent goals,
  approved actions). Previously only the audit log recorded them.
- `nexus audit-log [--limit N] [--action PREFIX] [--target TEXT] [--actor TEXT] [--json]`: a
  read-only view of the audit history (`ops/audit_view.py`).
- Dashboard Overview: **Platform health** panel, the `nexus doctor` report with the next step for
  anything that is not OK.
- Sandbox tests for the project creator (`pytest -m docker`, new `docker` marker): each template
  is installed, built and tested in the real sandbox.
- UI release gate for Workflow O: the 3D scene follows a backend event that the page did not
  cause (stop/resume through the API), over SSE, with no navigation.
- Documentation: one page per subject. New: INSTALLATION, CONFIGURATION, ADMIN_GUIDE,
  APPROVAL_AND_SECURITY, DOCKER_SANDBOX, SCHEDULER_OPERATIONS, BACKUP_AND_RECOVERY,
  NOTIFICATIONS, PROJECT_CREATOR, 3D_COMMAND_CENTRE, API_REFERENCE (generated by
  `scripts/gen_api_reference.py`, which fails on an undocumented endpoint), TROUBLESHOOTING,
  TESTING_AND_QA, RELEASE_NOTES, ACCEPTANCE_MATRIX, SECURITY_AUDIT, FINAL_COMPLETION_REPORT.
  Renamed: MULTI_AGENT → AGENT_SYSTEM, MEMORY → MEMORY_SYSTEM, AI_PROVIDER_STRATEGY →
  AI_PROVIDER_ROUTING, HYBRID_DEPLOYMENT → DEPLOYMENT. OPERATIONS is now an index.

### Fixed
- The scheduled cycle and health check would not have started after any `git pull` or
  `pyproject.toml` change: the task's `uv run` tried to reinstall NEXUS while the always-running
  API held `.venv\Scripts\nexus.exe` ("os error 32"). `run_nexus_task.ps1` now uses
  `uv run --no-sync`; upgrades run `uv sync` by hand with NEXUS closed (DEPLOYMENT §4). Found
  before it happened: `uv sync --dry-run` showed a pending reinstall on 2026-12-07, before the
  2026-12-08 02:00 run.
- The dependency cache's size cap (`NEXUS_DEP_CACHE_MAX_MB`) was only enforced by
  `nexus cache prune`; the daily cycle now enforces it after the worker (`cache_housekeeping`).
- A discovery run killed mid-way stayed `running` forever. Run interruption is recorded
  in-process, and the health check closes runs that have been running for over 3 hours as
  `interrupted`. Found by the Workflow Q recovery drill.
- The node-typescript project template's `npm test` (`node --test test/`) failed on Node 22; it
  now builds and runs `node --test` against the compiled output.
- The visual regression gate let a whole new panel through on the dark theme; it now compares
  at a 0.05 colour threshold with at most 0.2% of pixels different, and baselines were reviewed
  and regenerated.

### Security
- GitHub Actions are pinned to commit SHAs, and `actions/checkout` no longer persists the token
  (`persist-credentials: false`). Full audit: `docs/SECURITY_AUDIT.md` (pip-audit, npm audit,
  bandit, zizmor, gitleaks).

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
