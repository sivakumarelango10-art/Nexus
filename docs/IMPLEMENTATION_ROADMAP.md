# NEXUS AI — Implementation Roadmap

Phases are sequential. Each ends with a phase report containing real command output.

| Phase | Scope | Status |
|---|---|---|
| 0 | Environment audit, research, architecture, security model, docs | ✅ 2026-12-06 |
| 1 | GitHub auth resolution, read-only discovery, paginated inventory, SQLite, audit chain, API + CLI | ✅ implemented · ⏳ authenticated run pending `gh auth login` |
| 2 | Clone manager, technology detection, Docker sandbox, scanner selection & execution, findings | next |
| 3 | AI router + Gemini/Groq/Ollama adapters, quota manager, credential store, benchmarks | |
| 4 | Bug confirmation + minimal patch generation + rollback in sandbox | |
| 5 | Git wrapper, branches, commits, PRs on a disposable fixture repository | |
| 6 | Risk classifier + merge gate (diff pinning, checks, branch protection), fixture repo only | |
| 7 | Project Creator (research, scoring, naming, scaffolding, roadmap continuity) | |
| 8 | 3D command center per `MOTION_VFX_STANDARD.md` | |
| 9 | Scheduler, persistent queue, checkpoints, GitHub App, hybrid hosting | |
| 10 | Controlled pilot on 2–3 repos → portfolio-wide rollout, perf + security validation | |

## Phase 1 — acceptance criteria
- [x] Credential resolution env → gh → anonymous, token never persisted or logged
- [x] Login verified against configured owner (abort on mismatch)
- [x] Paginated discovery (Link header), authenticated and anonymous scopes
- [x] Metadata: visibility, owner, default branch, language(s), archived, fork, permissions,
      last commit, open PRs, open issues, branches, workflows, branch protection
- [x] Categorisation + operational classification with reasons
- [x] Missing/revoked detection limited to the observed scope
- [x] Rate-limit-aware enrichment that resumes across runs
- [x] SQLite persistence + hash-chained audit log + verification
- [x] Read-only enforcement in the client (tested)
- [x] Local API (127.0.0.1) and CLI
- [ ] Authenticated full-portfolio run (blocked: GitHub CLI not logged in)

## Phase 2 — plan (next)
1. `workspace/repositories/<owner>__<name>` clone manager: size pre-check, shallow clone, fetch-only updates,
   never touches a dirty tree.
2. Technology detector over manifests (package.json, pyproject, requirements, pom, go.mod, Cargo.toml,
   pubspec, Dockerfile, *.blend) → stack profile.
3. Sandbox runner (spec in SECURITY_MODEL §5) with tests proving isolation.
4. Scanner registry: select ruff/pyright/bandit/semgrep/eslint/tsc/gitleaks/trivy/pytest/vitest by profile;
   pinned tool images.
5. Findings model with confidence levels (confirmed / probable / smell / info) and evidence.
6. Pilot on 3 repositories chosen by the owner; read-only — no branches, no pushes.

## Phase 8 preview — command center screens
Overview · 3D command center · Repository explorer · Repository health · Autonomous tasks · AI providers ·
Project creator · Contributions · Activity history · System monitoring · Settings · Security & audit.
