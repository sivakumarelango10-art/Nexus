# Installation

NEXUS runs on one Windows 11 PC, for one GitHub owner. Everything is local: the API, the
dashboard, the database, the Docker sandbox and (optionally) the AI model.

## 1. Prerequisites

| Tool | Version | Used for |
|---|---|---|
| Windows 11 | — | Task Scheduler, Credential Manager, desktop toasts |
| Python | 3.13 via [`uv`](https://docs.astral.sh/uv/) | Backend (`uv` installs Python itself) |
| Node.js | 22 or newer (`>=20.9`) | Dashboard |
| Docker Desktop | current | The scan sandbox; required for scans and repairs |
| GitHub CLI `gh` | current, signed in | Read access to your repositories (private ones too) |
| Git | current | Clones |
| Ollama | optional | Local AI (`qwen3:4b`) and memory embeddings (`nomic-embed-text`) |

Hardware used for development: a laptop with an RTX A2000 (4 GB VRAM) and 62 GB free disk.
Scans need a few GB for clones and cache volumes.

## 2. Install

```powershell
git clone https://github.com/sivakumarelango10-art/Nexus.git F:\Nexus
```
```powershell
cd F:\Nexus; uv sync
```
```powershell
cd F:\Nexus\apps\dashboard; npm ci; npm run build
```
```powershell
gh auth login
```
Optional, for local AI:
```powershell
ollama pull qwen3:4b; ollama pull nomic-embed-text
```

## 3. Configure

1. Copy `.env.example` to `.env`. Every setting is explained in [CONFIGURATION](CONFIGURATION.md).
2. Generate the API control token and put it in `.env` as `NEXUS_API_TOKEN`:
   ```powershell
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
3. Optional cloud AI keys go in Credential Manager, not in `.env`:
   ```powershell
   uv run nexus keys set GEMINI_API_KEY_01
   ```
4. Leave `NEXUS_WRITE_ALLOWLIST` empty. NEXUS then writes only to its private fixture repository,
   and your other repositories stay read-only.

## 4. First run

```powershell
uv run nexus status
```
This checks the GitHub login, the expected owner and the rate limit.
```powershell
uv run nexus discover
```
This builds the read-only inventory of your repositories.
```powershell
uv run nexus doctor
```
This health-checks the database, backups, scheduler, Docker, AI, memory, notifications and disk.
On a fresh install the backups check fails until the first backup exists:
```powershell
uv run nexus backup
```

Start the API and dashboard, then open http://localhost:3000:
```powershell
.\scripts\windows\start_nexus.ps1
```

## 5. Make it autonomous

Register the daily cycle and the sign-in health check ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)):
```powershell
.\scripts\windows\register_daily_task.ps1 -At 02:00 -HealthCheckAtLogon -WakeToRun
```
Optionally start the API and dashboard at sign-in:
```powershell
.\scripts\windows\register_startup_task.ps1
```
In Docker Desktop, enable *Start Docker Desktop when you sign in*. The cycle can also start it.

## 6. Verify the installation

```powershell
uv run nexus fixture e2e
```
This proves the whole loop on the private fixture repository: scan, fix, PR, checks, gated merge.
Release verification (tests, lint, e2e) is in [TESTING_AND_QA](TESTING_AND_QA.md).

## 7. Uninstall

```powershell
Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle' -Confirm:$false
```
```powershell
Unregister-ScheduledTask -TaskName 'NEXUS AI health check' -Confirm:$false
```
```powershell
.\scripts\windows\register_startup_task.ps1 -Unregister
```
```powershell
uv run nexus cache clear
```
Then delete the folder. Keep `data\backups` if you may want the history back. Remove the
Credential Manager entries with `uv run nexus keys delete NAME`.
