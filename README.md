
# NEXUS AI

Local-first, multi-model autonomous software-engineering agent. NEXUS discovers authorized GitHub repositories, scans them in isolated Docker sandboxes, identifies and prioritizes confirmed bugs and security issues, and proposes meaningful improvements when no defects are found. It generates changes, verifies them, commits and pushes successful contributions to dedicated `nexus/*` feature branches, independently verifies remote results, and reports its work through configured notification channels. Pull request creation requires human approval, and merges remain human-only. NEXUS also proposes and scaffolds new projects and provides a live 3D command centre.

## Quick start (Windows, PowerShell)

```powershell
cd F:\Nexus
uv sync

# Configure the three separate GitHub credentials in Windows Credential Manager
uv run nexus keys set NEXUS_GITHUB_READ_TOKEN
uv run nexus keys set NEXUS_GITHUB_CLONE_TOKEN
uv run nexus keys set NEXUS_GITHUB_TOKEN
uv run nexus keys list

# Check configuration and system health
uv run nexus doctor
uv run nexus status

# Read-only repository inventory
uv run nexus discover

# Start the API and command centre
.\scripts\windows\start_nexus.ps1
```

Put AI provider keys in `.env` (template: `.env.example`) or, preferably, in Windows Credential Manager using `uv run nexus keys set GEMINI_API_KEY_01`. Without cloud keys, NEXUS can use local Ollama models.

Before enabling autonomous writes, configure the repository allowlists, branch-push policy, autonomy mode, and notification settings. Check that the emergency STOP is active or inactive as intended before starting a cycle. Do not enable production writes until the relevant policies and permissions have been reviewed.

## What a cycle does

`nexus cycle` plans and runs durable jobs using the SQLite queue, leases, retries, and per-repository exclusivity.

1. **Discover:** Refresh the authorized repository inventory using read-only GitHub access.
2. **Scan:** Scan repositories according to the configured scan limit and priority. Code execution takes place in Docker with restricted permissions, a read-only root filesystem, and network isolation for code execution.
3. **Prioritize:** Evaluate scan results and prioritize confirmed security issues, bugs, dependency problems, and reliability issues.
4. **Repair or improve:** Work only within the configured repository and branch-push policies. If no actionable defects or approved tasks exist, NEXUS can identify a useful, non-duplicate improvement.
5. **Validate:** Apply changes in an isolated workspace and run the applicable tests and verification checks. Changes that fail validation must not be treated as successful contributions.
6. **Commit and push:** Commit verified changes to dedicated `nexus/*` feature branches when branch-push permissions and policies allow it. Verify the remote branch and commit SHA.
7. **Report:** Record the actual scan, validation, commit, and push outcomes and send reports through configured notification channels.
8. **Project creation:** The project creator can propose and scaffold new projects according to its configured schedule and approval policies.

Pull request creation is approval-gated. NEXUS does not automatically merge changes. All merges remain under human control.

### Repository and write policies

The following settings have separate responsibilities:

- `NEXUS_SCAN_ALLOWLIST`: Controls which repositories may be scanned.
- `NEXUS_BRANCH_PUSH_ENABLED`: Enables or disables feature-branch pushes.
- `NEXUS_BRANCH_PUSH_SCOPE`: Defines the permitted branch-push scope.
- `NEXUS_BRANCH_PUSH_ALLOWLIST`: Restricts which repositories may receive feature-branch pushes.
- `NEXUS_WRITE_ALLOWLIST`: Controls repositories authorized for the broader write operations governed by this setting.
- `NEXUS_AUTO_OPEN_PR`: Controls automatic PR opening where explicitly permitted by the configured approval policy.
- `NEXUS_AUTO_MERGE`: Must remain disabled. Merges are human-only.

Repository discovery and scanning do not automatically grant permission to modify a repository. A repository must satisfy the applicable write and branch-push policies before changes can be pushed.

Emergency stop: `uv run nexus stop` (or the dashboard button) creates `data\STOP`. While STOP is active, NEXUS must not start new side effects. Resume only when you are ready to re-enable operations: `uv run nexus resume`.

## Commands

| **Command** | **Purpose** |
| --- | --- |
| `nexus status` / `discover` / `inventory` | GitHub authentication and read-only repository inventory |
| `nexus scan <repo> [--deep]` / `findings <repo>` | Sandboxed repository scan and findings |
| `nexus repair <repo> [--finding N] [--dry-run]` | Investigate and prepare a fix for a confirmed or probable finding |
| `nexus merge-pending` | Review eligible open NEXUS PRs; merging remains a human decision |
| `nexus fixture create\|seed\|e2e` | Private fixture and end-to-end testing |
| `nexus ideas [generate]` / `create [idea]` | Project creator |
| `nexus cycle` / `worker` / `jobs` | Orchestrator and job management |
| `nexus stop [--cancel]` / `resume` | Emergency stop and controlled resume |
| `nexus keys list\|set\|delete` / `ai status\|ask\|benchmark` | AI providers and credential management |
| `nexus audit-verify` / `audit-log` / `serve` | Audit chain and history, local API (127.0.0.1:8765) |
| `nexus doctor` / `health-check` | System health report and operational checks |
| `nexus autonomy …` / `approvals …` | Autonomy modes, repository policies, and approval decisions |
| `nexus agents …` / `memory …` | Multi-agent goals and long-term memory |
| `nexus fleet [--refresh]` / `cache status\|prune\|clear` / `backup [--verify-restore]` | Fleet scan state, dependency cache, and backups |

Every command and flag: `uv run nexus --help` and `uv run nexus COMMAND --help`.

## Verify

```powershell
# Backend checks
uv run ruff check backend tests scripts
uv run pyright
uv run pytest

# Docker and live integration tests
uv run pytest -m docker
uv run pytest -m live

# Dashboard checks
cd apps\dashboard
npm run lint
npm run typecheck
npm test
npm run build
npm run e2e
npm run e2e:perf
```

Docker and live GitHub tests should be run only in an isolated test environment with the required test configuration and authorization. Use a disposable test repository for end-to-end write and push tests. Do not disable the production STOP or use production repositories for scratch testing.

The full release checklist is in [TESTING_AND_QA](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/TESTING_AND_QA.md).

## Documentation

**Getting started and running it**

| **Doc** | **Purpose** |
| --- | --- |
| [INSTALLATION](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/INSTALLATION.md) | First install on Windows, step by step |
| [CONFIGURATION](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/CONFIGURATION.md) | Every setting, keys and secrets |
| [USER_GUIDE](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/USER_GUIDE.md) | Day-to-day use: dashboard pages, approvals, teaching NEXUS, stopping it |
| [ADMIN_GUIDE](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/ADMIN_GUIDE.md) | Routine checks, control, keys, retention, release verification |
| [SCHEDULER_OPERATIONS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/SCHEDULER_OPERATIONS.md) | The daily cycle, missed and interrupted runs, stuck jobs |
| [BACKUP_AND_RECOVERY](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/BACKUP_AND_RECOVERY.md) | Backups, restore drill, restoring for real |
| [NOTIFICATIONS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/NOTIFICATIONS.md) | Channels, setup, what is verified |
| [TROUBLESHOOTING](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/TROUBLESHOOTING.md) | Symptoms and fixes |
| [DEPLOYMENT](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/DEPLOYMENT.md) | What runs where, upgrades, resource limits |
| [OPERATIONS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/OPERATIONS.md) | Index of the operations pages |

**How it works**

| **Doc** | **Purpose** |
| --- | --- |
| [ARCHITECTURE](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/ARCHITECTURE.md) | Modules, diagrams, job lifecycle |
| [AGENT_SYSTEM](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/AGENT_SYSTEM.md) | The ten agents, goals, typed messages, locks, retries, recovery |
| [MEMORY_SYSTEM](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/MEMORY_SYSTEM.md) | Long-term memory: what is kept, ranking, dedupe, secrets, corrections |
| [AI_PROVIDER_ROUTING](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/AI_PROVIDER_ROUTING.md) | Ollama / Groq / Gemini routing, breaker and quota policy |
| [AUTONOMOUS_REPAIR](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/AUTONOMOUS_REPAIR.md) | From finding to verified fix, feature branch, PR approval, risk tiers, guarantees |
| [AUTONOMY](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/AUTONOMY.md) | Autonomy modes 1–5, repository policies, approvals, kill switch |
| [APPROVAL_AND_SECURITY](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/APPROVAL_AND_SECURITY.md) | Approving operations, emergency stop, audit history, tokens |
| [DOCKER_SANDBOX](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/DOCKER_SANDBOX.md) | Sandbox isolation and the dependency cache |
| [REPOSITORY_SCANNING](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/REPOSITORY_SCANNING.md) | Scan results, coverage, health cap, evidence, false-positive triage |
| [PROJECT_CREATOR](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/PROJECT_CREATOR.md) | Ideas, templates, creating a repository |
| [3D_COMMAND_CENTRE](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/3D_COMMAND_CENTRE.md) | The live 3D view, fallbacks, UI gates |
| [API_REFERENCE](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/API_REFERENCE.md) | Every API endpoint (generated) |
| [GITHUB_INTEGRATION](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/GITHUB_INTEGRATION.md) | Authentication, discovery, writer |
| [SECURITY_MODEL](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/SECURITY_MODEL.md) | Threats, permission matrix, sandbox, write path |
| [DATA_MODEL](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/DATA_MODEL.md) | Tables |
| [PROJECT_SPECIFICATION](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/PROJECT_SPECIFICATION.md) | Scope, configuration, KPIs |
| [DECISION_LOG](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/DECISION_LOG.md) | Architecture decisions |
| [MOTION_VFX_STANDARD](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/MOTION_VFX_STANDARD.md) | Animation, transitions, VFX, robustness |

**Verification and status**

| **Doc** | **Purpose** |
| --- | --- |
| [FINAL_COMPLETION_REPORT](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/FINAL_COMPLETION_REPORT.md) | Completion decision, evidence, blockers |
| [ACCEPTANCE_MATRIX](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/ACCEPTANCE_MATRIX.md) | Every requirement with its status and evidence |
| [TESTING_AND_QA](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/TESTING_AND_QA.md) | Release checklist, results, workflows A–Q |
| [RELEASE_NOTES](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/RELEASE_NOTES.md) | What changed in this release, known limitations |
| [SECURITY_AUDIT](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/SECURITY_AUDIT.md) | Security audit of NEXUS itself |
| [FLEET_FINDINGS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/FLEET_FINDINGS.md) | Evidence and repair proposals for the open findings in the owner's repositories |
| [TESTING_STRATEGY](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/TESTING_STRATEGY.md) | Test layers, UI release gates |
| [QA_WORKFLOWS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/QA_WORKFLOWS.md) | Workflows A–I mapped step by step to tests |
| [PRODUCTION_READINESS](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/PRODUCTION_READINESS.md) | Release decision of 2026-12-06 (superseded by the completion report) |
| [MASTER_SYSTEM_AUDIT](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/MASTER_SYSTEM_AUDIT.md) | 2026-12-06 audit findings and fixes |
| [IMPLEMENTATION_TRACKER](https://github.com/sivakumarelango10-art/Nexus/blob/main/docs/IMPLEMENTATION_TRACKER.md) | Resumable status of the master specification |
| [CHANGELOG](https://github.com/sivakumarelango10-art/Nexus/blob/main/CHANGELOG.md) | Notable changes |
