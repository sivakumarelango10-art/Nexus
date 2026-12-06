# Changelog

All notable changes to NEXUS AI. Dates are commit dates (UTC).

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
