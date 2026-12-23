# NEXUS AI

NEXUS looks after a portfolio of GitHub repositories from one Windows PC. It scans the
repositories you allow in a Docker sandbox, finds bugs and security problems, writes and tests
fixes, and publishes them as far as you have said it may. Every step is recorded in a
tamper-evident log, and one button stops everything.

It runs locally. Your code, the database, the logs and (if you like) the AI model stay on your PC.

[Install](#install) | [Configure](#configure) | [Autonomy and approvals](#autonomy-and-approvals) |
[Daily contribution](#daily-contribution-check) | [Online and offline](#online-and-offline) |
[Test](#test) | [Documentation](#documentation) | [Security](SECURITY.md) | [Contributing](CONTRIBUTING.md)

## Why it exists

A person with many repositories cannot keep all of them healthy. Dependencies age, tests break
and security advisories pile up in the ones nobody opened this month. NEXUS does that upkeep and
leaves the decisions that matter to a person. Three rules shape it:

- **Real work only.** A contribution is a verified fix or a useful improvement. NEXUS makes no
  empty commits and no filler.
- **Rules in code.** The AI proposes; plain, tested code decides what may happen. Text in a
  repository can never change a rule.
- **Honest status.** Skipped, failed and unknown are shown as such, never as success.

## What it does

| Area | What you get |
|---|---|
| Discovery | A read-only inventory of the repositories your GitHub login can see |
| Scanning | Build, tests, lint, types, dependency and secret checks in a locked-down container |
| Repair | A small patch for one finding, tested on a fresh copy, reviewed by separate agents |
| Publishing | A `nexus/*` branch, then a pull request, as far as policy and approvals allow |
| Daily check | At 12:10 AM IST: is there a real GitHub contribution today? If not, do useful work |
| Monitoring | Allowed repositories are scanned again during the day, changed ones first |
| Offline work | A local model answers, work goes on in local copies, publishing waits for the internet |
| Dashboard | Live 3D command centre, approvals, agents, chat, voice, notifications, audit history |
| Control | Five autonomy modes, limits per repository, approvals, emergency stop, audit log |

## Architecture

```mermaid
flowchart LR
  UI[Dashboard<br/>Next.js] --> API[API<br/>FastAPI, loopback only]
  CLI[nexus CLI] --> CORE
  TASK[Task Scheduler<br/>12:10 AM IST] --> CLI
  API --> CORE[Queue, cycle, monitor]
  CORE --> AGENTS[Ten agents<br/>typed messages, locks]
  AGENTS --> POLICY{Policy and approvals}
  AGENTS --> BOX[Docker sandbox]
  AGENTS --> AI[AI router<br/>Ollama, Gemini, Groq]
  POLICY --> GH[GitHub writer]
  CORE --> DB[(SQLite<br/>queue, memory, audit chain)]
```

One Python process owns all state. The GitHub client that reads cannot write; a separate writer
asks the policy before every request. Details: [ARCHITECTURE](docs/ARCHITECTURE.md),
[API_REFERENCE](docs/API_REFERENCE.md), [DATA_MODEL](docs/DATA_MODEL.md).

**Built with:** Python 3.13, FastAPI, SQLAlchemy and SQLite; Next.js, React, TypeScript and
React Three Fiber; Docker; Ollama, Gemini and Groq; pytest, Vitest and Playwright.

### How the agents work together

A manager splits each goal into tasks. Ten roles (manager, research, repository analyst,
architect, security, developer, tester, reviewer, DevOps, documentation) pass typed messages
through the database. Locks stop two agents from using one repository copy at the same time.
Tasks have leases and checkpoints, so after a crash or restart the work goes on where it stopped.
Failed work is retried with a growing pause, and only as often as its limit allows. See
[AGENT_SYSTEM](docs/AGENT_SYSTEM.md).

## Install

You need Windows 11, [uv](https://docs.astral.sh/uv/), Node.js 22, Git, Docker Desktop and the
GitHub CLI. Ollama is optional. The full guide is [INSTALLATION](docs/INSTALLATION.md).

```powershell
git clone https://github.com/sivakumarelango10-art/Nexus.git F:\Nexus
cd F:\Nexus
uv sync
Copy-Item .env.example .env
cd apps\dashboard; npm ci; npm run build; cd ..\..
gh auth login
uv run nexus discover
uv run nexus doctor
.\scripts\windows\start_nexus.ps1
```

Then open http://localhost:3000.

## Configure

Settings live in `.env`; `.env.example` lists every one, and [CONFIGURATION](docs/CONFIGURATION.md)
explains them. The ones to know first:

| Setting | What it decides |
|---|---|
| `NEXUS_GITHUB_OWNER` | The account NEXUS works for. It refuses to run for another one |
| `NEXUS_SCAN_ALLOWLIST` | Which repositories may be scanned |
| `NEXUS_BRANCH_PUSH_ENABLED`, `NEXUS_BRANCH_PUSH_ALLOWLIST` | Which repositories may receive `nexus/*` branches |
| `NEXUS_WRITE_ALLOWLIST` | Which repositories may receive pull requests |
| `NEXUS_CLOUD_AI_ALLOWED_REPOS` | Which repositories' code may be sent to a cloud model. Empty: none |
| `NEXUS_API_TOKEN` | Needed for every action in the dashboard. Without it, actions are off |

**Keys never go into `.env`.** They are typed into a hidden prompt and kept in Windows Credential
Manager:

```powershell
uv run nexus keys set GEMINI_API_KEY_01
uv run nexus keys set SARVAM_API_KEY
uv run nexus keys list
```

### Local AI

```powershell
ollama pull qwen3:4b
ollama pull nomic-embed-text
uv run nexus ai status
```

`qwen3:4b` needs about 2.5 GB and fits a graphics card with 4 GB of memory. A larger model gives
better patches if the hardware allows it; set it with `OLLAMA_MODEL`. Routing and limits:
[AI_PROVIDER_ROUTING](docs/AI_PROVIDER_ROUTING.md).

## Autonomy and approvals

| Mode | NEXUS does on its own | It asks you before |
|---|---|---|
| 1 Observe | Scans and reports | Nothing else happens |
| 2 Analyze | Also uses AI for diagnosis and advice | Nothing else happens |
| 3 Assist | Also prepares, tests and pushes fixes to `nexus/*` branches | Pull requests, merges, new repositories |
| 4 Controlled | The same on your repositories; opens pull requests by itself only in the private test repository | Pull requests, merges, new repositories |
| 5 Full workflow | The same on your repositories; runs the whole pipeline only in the private test repository | Pull requests, merges, new repositories |

The mode that applies is the **lower** of the global limit and the repository's own mode, and the
allowlists above always apply on top. In every mode, opening a pull request on a real repository,
merging into one and creating a new one need a person. Changes to CI, secrets or NEXUS's own rules are never published
automatically.

Requests wait on the **Autonomy & approvals** page:

- A request that nobody answers in 7 days expires and nothing happens. Use **Ask me again**
  for a new repository; for fixes NEXUS asks again itself.
- While the emergency stop is on, you can reject but not approve, because an approved action could
  not run.
- An approval is valid once, for exactly the change it shows.

More in [AUTONOMY](docs/AUTONOMY.md).

**Stop everything:** the **Emergency stop** button, or `uv run nexus stop`. It survives restarts
until someone resumes it with a reason:

```powershell
uv run nexus resume --reason "why it is safe again" --confirm
```

## GitHub access

NEXUS uses the permissions of the connected account and narrows them with its allowlists. Reading
and writing can use separate tokens. Branch names always start with `nexus/`; force pushes,
history rewrites and deleting repositories are not implemented at all. See
[GITHUB_INTEGRATION](docs/GITHUB_INTEGRATION.md).

## Daily contribution check

There is one schedule: **12:10 AM IST**.

1. Ask GitHub whether this India day already has a contribution.
2. If not, do the normal work: scan, choose a real problem or improvement, fix it, test it, publish it.
3. Ask GitHub again and write down the result, with the reason if there is none.

If the PC was off, asleep or offline, the check runs once it is back. It asks first, so nothing is
done twice.

```powershell
uv run nexus contribution
uv run nexus contribution history
.\scripts\windows\register_daily_task.ps1 -At 00:10 -HealthCheckAtLogon -WakeToRun
```

Good to know: GitHub counts commits on the **default branch** and **opened pull requests**. A
`nexus/*` branch alone is not a contribution. NEXUS prepares and pushes the work, and it counts once
you approve the pull request; no mode skips that approval on a real repository. NEXUS never invents work to fill a day. A PC that is
off cannot work either; that needs an always-on machine. See
[SCHEDULER_OPERATIONS](docs/SCHEDULER_OPERATIONS.md).

## Online and offline

| | Online | Offline |
|---|---|---|
| AI | Local model, or a cloud model where you allow it | Local model |
| Scan, fix, test | Yes | Yes, for repositories with a local copy |
| Push, pull request, merge | As policy allows | Wait in the queue, then all checks run again before publishing |

A cloud provider that is out of credit or over its limit is left alone until its pause is over,
also after a restart.

## Everyday commands

| Command | Purpose |
|---|---|
| `nexus status`, `nexus doctor` | Login and rate limit, full health report |
| `nexus scan REPO`, `nexus findings REPO` | Scan one repository, list its findings |
| `nexus repair REPO --dry-run` | Prepare and test a fix without publishing |
| `nexus cycle`, `nexus worker`, `nexus jobs` | Run the daily cycle, run the queue, see jobs |
| `nexus contribution` | Ask GitHub about today |
| `nexus autonomy show`, `nexus approvals list` | Rules, and what waits for you |
| `nexus agents status`, `nexus memory list` | Agents and long-term memory |
| `nexus backup --verify-restore`, `nexus audit-verify` | Test a backup, check the audit chain |
| `nexus stop`, `nexus resume` | Emergency stop and resume |

Put `uv run` in front. All options: `uv run nexus COMMAND --help`.

## Test

```powershell
uv run ruff check backend tests
uv run pyright
uv run pytest
cd apps\dashboard
npm run lint; npm run typecheck; npm test; npm run build
npm run e2e
```

Docker tests (`uv run pytest -m docker`) and read-only GitHub tests (`uv run pytest -m live`) are
opt-in. The release checklist is in [TESTING_AND_QA](docs/TESTING_AND_QA.md).

## Deploy

NEXUS is one local installation, reachable from this PC only. For your phone, use Tailscale Serve;
never open the ports to the internet. Upgrades, backups and remote access are in
[DEPLOYMENT](docs/DEPLOYMENT.md) and [BACKUP_AND_RECOVERY](docs/BACKUP_AND_RECOVERY.md).

## When something is wrong

Start with `uv run nexus doctor`: it names the problem and the command that fixes it.

| You see | Do this |
|---|---|
| Approve is greyed out | The emergency stop is on, or the request expired. The page says which |
| "NEXUS API is not reachable" | `.\scripts\windows\start_nexus.ps1` |
| Scans fail with "docker is not running" | Start Docker Desktop |
| No contribution today | `uv run nexus contribution` names the reason |

More in [TROUBLESHOOTING](docs/TROUBLESHOOTING.md).

## Roadmap

- **Next:** web research for the agents, with sources, and controlled self-repair of NEXUS itself
  (tested, reversible, with a person's approval for its own rules).
- **Later:** an always-on worker for days when the PC is off, and larger local models.

Finished phases are in the [implementation roadmap](docs/IMPLEMENTATION_ROADMAP.md) and the
[changelog](CHANGELOG.md).

## Documentation

**Getting started and running it**

| **Doc** | **Purpose** |
| --- | --- |
| [INSTALLATION](docs/INSTALLATION.md) | First install on Windows, step by step |
| [CONFIGURATION](docs/CONFIGURATION.md) | Every setting, keys and secrets |
| [USER_GUIDE](docs/USER_GUIDE.md) | Day-to-day use: dashboard pages, approvals, teaching NEXUS, stopping it |
| [ADMIN_GUIDE](docs/ADMIN_GUIDE.md) | Routine checks, control, keys, retention, release verification |
| [SCHEDULER_OPERATIONS](docs/SCHEDULER_OPERATIONS.md) | The daily cycle, missed and interrupted runs, stuck jobs |
| [BACKUP_AND_RECOVERY](docs/BACKUP_AND_RECOVERY.md) | Backups, restore drill, restoring for real |
| [AGENT_CHAT](docs/AGENT_CHAT.md) and [VOICE](docs/VOICE.md) | Asking agents questions in text or speech |
| [NOTIFICATIONS](docs/NOTIFICATIONS.md) | Channels, setup, what is verified |
| [TROUBLESHOOTING](docs/TROUBLESHOOTING.md) | Symptoms and fixes |
| [DEPLOYMENT](docs/DEPLOYMENT.md) | What runs where, upgrades, resource limits |
| [OPERATIONS](docs/OPERATIONS.md) | Index of the operations pages |

**How it works**

| **Doc** | **Purpose** |
| --- | --- |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | Modules, diagrams, job lifecycle |
| [AGENT_SYSTEM](docs/AGENT_SYSTEM.md) | The ten agents, goals, typed messages, locks, retries, recovery |
| [MEMORY_SYSTEM](docs/MEMORY_SYSTEM.md) | Long-term memory: what is kept, ranking, dedupe, secrets, corrections |
| [AI_PROVIDER_ROUTING](docs/AI_PROVIDER_ROUTING.md) | Ollama / Groq / Gemini routing, breaker and quota policy |
| [AUTONOMOUS_REPAIR](docs/AUTONOMOUS_REPAIR.md) | From finding to verified fix, feature branch, PR approval, risk tiers, guarantees |
| [AUTONOMY](docs/AUTONOMY.md) | Autonomy modes 1–5, repository policies, approvals, kill switch |
| [APPROVAL_AND_SECURITY](docs/APPROVAL_AND_SECURITY.md) | Approving operations, emergency stop, audit history, tokens |
| [DOCKER_SANDBOX](docs/DOCKER_SANDBOX.md) | Sandbox isolation and the dependency cache |
| [REPOSITORY_SCANNING](docs/REPOSITORY_SCANNING.md) | Scan results, coverage, health cap, evidence, false-positive triage |
| [PROJECT_CREATOR](docs/PROJECT_CREATOR.md) | Ideas, templates, creating a repository |
| [3D_COMMAND_CENTRE](docs/3D_COMMAND_CENTRE.md) | The live 3D view, fallbacks, UI gates |
| [API_REFERENCE](docs/API_REFERENCE.md) | Every API endpoint (generated) |
| [GITHUB_INTEGRATION](docs/GITHUB_INTEGRATION.md) | Authentication, discovery, writer |
| [SECURITY_MODEL](docs/SECURITY_MODEL.md) | Threats, permission matrix, sandbox, write path |
| [DATA_MODEL](docs/DATA_MODEL.md) | Tables |
| [PROJECT_SPECIFICATION](docs/PROJECT_SPECIFICATION.md) | Scope, configuration, KPIs |
| [DECISION_LOG](docs/DECISION_LOG.md) | Architecture decisions |
| [MOTION_VFX_STANDARD](docs/MOTION_VFX_STANDARD.md) | Animation, transitions, VFX, robustness |

**Verification and status**

| **Doc** | **Purpose** |
| --- | --- |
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
| [IMPLEMENTATION_ROADMAP](docs/IMPLEMENTATION_ROADMAP.md) | The build phases |
| [CHANGELOG](CHANGELOG.md) | Notable changes |

## License and ownership

NEXUS AI belongs to the owner of this repository, GitHub account
[sivakumarelango10-art](https://github.com/sivakumarelango10-art) (Elango S), and is released
under the [MIT License](LICENSE). Report security problems as described in [SECURITY](SECURITY.md).
Third-party packages keep their own licenses.
