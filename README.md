# NEXUS AI

Local-first, multi-model autonomous software-engineering agent with GitHub-wide repository
intelligence and (Phase 8) an animated 3D command center.

**Current status:** Phase 0 (architecture & research) complete · Phase 1 (read-only GitHub
inventory) implemented. See [docs/IMPLEMENTATION_ROADMAP.md](docs/IMPLEMENTATION_ROADMAP.md).

## Quick start (Windows, PowerShell)

```powershell
cd F:\Nexus
uv sync                       # create .venv and install dependencies
gh auth login                 # once — lets NEXUS see private repositories
uv run nexus status           # auth mode, login, rate limit
uv run nexus discover         # read-only repository discovery + enrichment
uv run nexus inventory        # table of discovered repositories
uv run nexus serve            # local API at http://127.0.0.1:8765/docs
uv run pytest                 # tests
```

Without `gh auth login`, NEXUS runs in anonymous mode: public repositories only, 60 API calls/hour,
and enrichment continues across runs as the rate budget allows.

## Safety in Phase 1

- GitHub client is **read-only** (GET/HEAD only) — enforced in code and tested.
- No credential is stored; the GitHub CLI's token is borrowed in memory per run.
- Logs and audit entries are secret-redacted; the audit log is hash-chained (`nexus audit-verify`).
- The API listens on `127.0.0.1` only.

## Documentation

| Doc | Purpose |
|---|---|
| [PROJECT_SPECIFICATION](docs/PROJECT_SPECIFICATION.md) | Scope, configuration, KPIs |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | Modules, diagrams, job lifecycle |
| [SECURITY_MODEL](docs/SECURITY_MODEL.md) | Threats, permission matrix, sandbox |
| [DATA_MODEL](docs/DATA_MODEL.md) | Tables now and planned |
| [AI_PROVIDER_STRATEGY](docs/AI_PROVIDER_STRATEGY.md) | Gemini / Groq / Ollama routing and quota policy |
| [GITHUB_INTEGRATION](docs/GITHUB_INTEGRATION.md) | Auth stages, discovery semantics |
| [HYBRID_DEPLOYMENT](docs/HYBRID_DEPLOYMENT.md) | Cloud/local split, free-tier constraints |
| [TESTING_STRATEGY](docs/TESTING_STRATEGY.md) | Test layers, UI release gates |
| [MOTION_VFX_STANDARD](docs/MOTION_VFX_STANDARD.md) | Animation, transitions, VFX, robustness |
| [DECISION_LOG](docs/DECISION_LOG.md) | Architecture decisions |
