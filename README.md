# NEXUS AI

Local-first, multi-model autonomous software-engineering agent. It inventories every repository
of one GitHub owner, scans them in a hardened Docker sandbox, fixes confirmed bugs with AI, proves
each fix, opens pull requests, merges only low-risk verified changes, proposes and scaffolds new
projects, and shows all of it live in an animated 3D command center.

**Status:** implementation complete; operational verification still waits on three
owner-side items (a real email/Telegram send, the decision on a pending project approval, an
on-time 02:00 run on mains power). What is verified, and how, is in
[ACCEPTANCE_MATRIX](docs/ACCEPTANCE_MATRIX.md) and
[FINAL_COMPLETION_REPORT](docs/FINAL_COMPLETION_REPORT.md). What changed:
[RELEASE_NOTES](docs/RELEASE_NOTES.md).

## Quick start (Windows, PowerShell)

```powershell
cd F:\Nexus
uv sync                                   # backend dependencies (.venv)
gh auth login                             # once: lets NEXUS see private repositories
uv run nexus status                       # auth, login, rate limit
uv run nexus discover                     # read-only inventory of all repositories
uv run nexus cycle                        # one full autonomous cycle (see below)
.\scripts\windows\start_nexus.ps1         # API + command center at http://localhost:3000
```

Put AI keys in `.env` (template: `.env.example`) or, better, in Windows Credential Manager with
`uv run nexus keys set GEMINI_API_KEY_01`. Without cloud keys NEXUS uses local Ollama only.

## What a cycle does

`nexus cycle` plans and runs durable jobs (SQLite queue with leases, retries and per-repository
exclusivity):

1. **discover**: refresh the inventory (read-only).
2. **scan**: oldest-scanned repositories first (`NEXUS_DAILY_SCAN_LIMIT`). Code runs only in
   Docker: non-root, no capabilities, read-only root, no network for code execution.
3. **repair**: for repositories in the write scope only (the private `nexus-sandbox-fixture` and
   `NEXUS_WRITE_ALLOWLIST`). An AI patch is applied to a copy and re-verified in the sandbox, then a
   PR is opened.
4. **merge_pending**: the merge gate merges only `low`-risk, verified PRs, pinned to the verified SHA.
5. **create_project**: weekly, one private starter repository from the best-scored idea.

Existing repositories are never written unless you add them to `NEXUS_WRITE_ALLOWLIST`. For them,
verified fixes are kept as local proposals (`nexus repair <repo> --dry-run`).

Emergency stop: `uv run nexus stop` (or the dashboard button) creates `data\STOP`; no new side
effect starts until `uv run nexus resume`.

## Commands

| Command | Purpose |
|---|---|
| `nexus status` / `discover` / `inventory` | GitHub auth and read-only inventory |
| `nexus scan <repo> [--deep]` / `findings <repo>` | Sandboxed scan and its findings |
| `nexus repair <repo> [--finding N] [--dry-run]` | Fix one confirmed/probable finding |
| `nexus merge-pending` | Re-evaluate the merge gate for open NEXUS PRs |
| `nexus fixture create\|seed\|e2e` | Private fixture and the full end-to-end proof |
| `nexus ideas [generate]` / `create [idea]` | Project creator |
| `nexus cycle` / `worker` / `jobs` | Orchestrator |
| `nexus stop [--cancel]` / `resume` | Emergency stop |
| `nexus keys list\|set\|delete` / `ai status\|ask\|benchmark` | AI providers |
| `nexus audit-verify` / `audit-log` / `serve` | Audit chain and history, local API (127.0.0.1:8765) |
| `nexus doctor` / `health-check` | One health report with next steps; missed and interrupted cycles |
| `nexus autonomy …` / `approvals …` | Autonomy modes, repository policies, approval decisions |
| `nexus agents …` / `memory …` | Multi-agent goals, long-term memory |
| `nexus fleet [--refresh]` / `cache status\|prune\|clear` / `backup [--verify-restore]` | Fleet scan state, dependency cache, backups |

Every command and flag: `uv run nexus --help` and `uv run nexus COMMAND --help`.

## Verify

```powershell
uv run ruff check backend tests scripts; uv run pyright; uv run pytest   # backend
uv run pytest -m docker; uv run pytest -m live                            # sandbox, real GitHub
cd apps\dashboard; npm run lint; npm run typecheck; npm test              # dashboard unit
npm run build; npm run e2e                                                # UI release gates
npm run e2e:perf                                                          # frame-time gate on the GPU
```

The full release checklist is in [TESTING_AND_QA](docs/TESTING_AND_QA.md).

## Documentation

**Getting started and running it**

| Doc | Purpose |
|---|---|
| [INSTALLATION](docs/INSTALLATION.md) | First install on Windows, step by step |
| [CONFIGURATION](docs/CONFIGURATION.md) | Every setting, keys and secrets |
| [USER_GUIDE](docs/USER_GUIDE.md) | Day-to-day use: dashboard pages, approvals, teaching NEXUS, stopping it |
| [ADMIN_GUIDE](docs/ADMIN_GUIDE.md) | Routine checks, control, keys, retention, release verification |
| [SCHEDULER_OPERATIONS](docs/SCHEDULER_OPERATIONS.md) | The daily cycle, missed and interrupted runs, stuck jobs |
| [BACKUP_AND_RECOVERY](docs/BACKUP_AND_RECOVERY.md) | Backups, restore drill, restoring for real |
| [NOTIFICATIONS](docs/NOTIFICATIONS.md) | Channels, setup, what is verified |
| [TROUBLESHOOTING](docs/TROUBLESHOOTING.md) | Symptoms and fixes |
| [DEPLOYMENT](docs/DEPLOYMENT.md) | What runs where, upgrades, resource limits |
| [OPERATIONS](docs/OPERATIONS.md) | Index of the operations pages |

**How it works**

| Doc | Purpose |
|---|---|
| [ARCHITECTURE](docs/ARCHITECTURE.md) | Modules, diagrams, job lifecycle |
| [AGENT_SYSTEM](docs/AGENT_SYSTEM.md) | The ten agents, goals, typed messages, locks, retries, recovery |
| [MEMORY_SYSTEM](docs/MEMORY_SYSTEM.md) | Long-term memory: what is kept, ranking, dedupe, secrets, corrections |
| [AI_PROVIDER_ROUTING](docs/AI_PROVIDER_ROUTING.md) | Ollama / Groq / Gemini routing, breaker and quota policy |
| [AUTONOMOUS_REPAIR](docs/AUTONOMOUS_REPAIR.md) | From finding to verified fix, PR and gated merge; risk tiers; guarantees |
| [AUTONOMY](docs/AUTONOMY.md) | Autonomy modes 1–5, repository policies, approvals, kill switch |
| [APPROVAL_AND_SECURITY](docs/APPROVAL_AND_SECURITY.md) | Approving operations, emergency stop, audit history, tokens |
| [DOCKER_SANDBOX](docs/DOCKER_SANDBOX.md) | Sandbox isolation and the dependency cache |
| [REPOSITORY_SCANNING](docs/REPOSITORY_SCANNING.md) | Scan results, coverage, health cap, evidence, false-positive triage |
| [PROJECT_CREATOR](docs/PROJECT_CREATOR.md) | Ideas, templates, creating a repository |
| [3D_COMMAND_CENTRE](docs/3D_COMMAND_CENTRE.md) | The live 3D view, fallbacks, UI gates |
| [API_REFERENCE](docs/API_REFERENCE.md) | Every API endpoint (generated) |
| [GITHUB_INTEGRATION](docs/GITHUB_INTEGRATION.md) | Auth, discovery, writer |
| [SECURITY_MODEL](docs/SECURITY_MODEL.md) | Threats, permission matrix, sandbox, write path |
| [DATA_MODEL](docs/DATA_MODEL.md) | Tables |
| [PROJECT_SPECIFICATION](docs/PROJECT_SPECIFICATION.md) | Scope, configuration, KPIs |
| [DECISION_LOG](docs/DECISION_LOG.md) | Architecture decisions |
| [MOTION_VFX_STANDARD](docs/MOTION_VFX_STANDARD.md) | Animation, transitions, VFX, robustness |

**Verification and status**

| Doc | Purpose |
|---|---|
| [FINAL_COMPLETION_REPORT](docs/FINAL_COMPLETION_REPORT.md) | Completion decision, evidence, blockers |
| [ACCEPTANCE_MATRIX](docs/ACCEPTANCE_MATRIX.md) | Every requirement with its status and evidence |
| [TESTING_AND_QA](docs/TESTING_AND_QA.md) | Release checklist, results, workflows A–Q |
| [RELEASE_NOTES](docs/RELEASE_NOTES.md) | What changed in this release, known limitations |
| [SECURITY_AUDIT](docs/SECURITY_AUDIT.md) | Security audit of NEXUS itself |
| [FLEET_FINDINGS](docs/FLEET_FINDINGS.md) | Evidence and repair proposals for the open findings in the owner's repositories |
| [TESTING_STRATEGY](docs/TESTING_STRATEGY.md) | Test layers, UI release gates |
| [QA_WORKFLOWS](docs/QA_WORKFLOWS.md) | Workflows A–I mapped step by step to tests |
| [PRODUCTION_READINESS](docs/PRODUCTION_READINESS.md) | Release decision of 2026-12-06 (superseded by the completion report) |
| [MASTER_SYSTEM_AUDIT](docs/MASTER_SYSTEM_AUDIT.md) | 2026-12-06 audit findings and fixes |
| [IMPLEMENTATION_TRACKER](docs/IMPLEMENTATION_TRACKER.md) | Resumable status of the master specification |
| [CHANGELOG](CHANGELOG.md) | Notable changes |
