# NEXUS AI

Local-first, multi-model autonomous software-engineering agent. It inventories every repository
of one GitHub owner, scans them in a hardened Docker sandbox, fixes confirmed bugs with AI, proves
each fix, opens pull requests, merges only low-risk verified changes, proposes and scaffolds new
projects, and shows all of it live in an animated 3D command center.

**Status:** Phases 0–10 implemented, with real-world evidence in
[docs/IMPLEMENTATION_ROADMAP.md](docs/IMPLEMENTATION_ROADMAP.md).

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
| `nexus audit-verify` / `serve` | Audit chain, local API (127.0.0.1:8765) |

## Verify

```powershell
uv run ruff check backend tests; uv run pyright; uv run pytest      # backend
cd apps\dashboard; npm run lint; npm run typecheck; npm test         # dashboard unit
npm run build; npm run e2e                                           # 10 UI release gates
npm run e2e:perf                                                     # frame-time gate on the GPU
```

## Documentation

| Doc | Purpose |
|---|---|
| [USER_GUIDE](docs/USER_GUIDE.md) | Day-to-day use: dashboard pages, approvals, teaching NEXUS, stopping it |
| [AUTONOMOUS_REPAIR](docs/AUTONOMOUS_REPAIR.md) | From finding to verified fix, PR and gated merge; risk tiers; guarantees |
| [FLEET_FINDINGS](docs/FLEET_FINDINGS.md) | Evidence and repair proposals for the open findings in the owner's repositories |
| [QA_WORKFLOWS](docs/QA_WORKFLOWS.md) | Integration workflows A–I: tests and real evidence per step, and what is not covered |
| [OPERATIONS](docs/OPERATIONS.md) | Setup, keys, scheduler, dashboard, backups and restore, troubleshooting |
| [AUTONOMY](docs/AUTONOMY.md) | Autonomy modes 1–5, repository policies, approvals, kill switch |
| [MULTI_AGENT](docs/MULTI_AGENT.md) | The ten agents, goals, typed messages, locks, retries, recovery |
| [MEMORY](docs/MEMORY.md) | Long-term memory: what is kept, ranking, dedupe, secrets, corrections |
| [REPOSITORY_SCANNING](docs/REPOSITORY_SCANNING.md) | Scan results, coverage, health cap, evidence, false-positive triage |
| [MASTER_SYSTEM_AUDIT](docs/MASTER_SYSTEM_AUDIT.md) | 2026-12-06 audit findings and fixes |
| [PRODUCTION_READINESS](docs/PRODUCTION_READINESS.md) | Release decision and gates |
| [IMPLEMENTATION_TRACKER](docs/IMPLEMENTATION_TRACKER.md) | Resumable status of the master specification |
| [CHANGELOG](CHANGELOG.md) | Notable changes |
| [PROJECT_SPECIFICATION](docs/PROJECT_SPECIFICATION.md) | Scope, configuration, KPIs |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | Modules, diagrams, job lifecycle |
| [SECURITY_MODEL](docs/SECURITY_MODEL.md) | Threats, permission matrix, sandbox, write path |
| [DATA_MODEL](docs/DATA_MODEL.md) | Tables |
| [AI_PROVIDER_STRATEGY](docs/AI_PROVIDER_STRATEGY.md) | Gemini / Groq / Ollama routing and quota policy |
| [GITHUB_INTEGRATION](docs/GITHUB_INTEGRATION.md) | Auth, discovery, writer |
| [HYBRID_DEPLOYMENT](docs/HYBRID_DEPLOYMENT.md) | Local scheduler + GitHub Actions split |
| [TESTING_STRATEGY](docs/TESTING_STRATEGY.md) | Test layers, UI release gates |
| [MOTION_VFX_STANDARD](docs/MOTION_VFX_STANDARD.md) | Animation, transitions, VFX, robustness |
| [DECISION_LOG](docs/DECISION_LOG.md) | Architecture decisions |
