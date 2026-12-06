# NEXUS AI — Implementation Roadmap

Phases are sequential. Each ends with a phase report containing real command output.

| Phase | Scope | Status |
|---|---|---|
| 0 | Environment audit, research, architecture, security model, docs | ✅ |
| 1 | GitHub auth, read-only discovery, inventory, SQLite, audit chain, API + CLI | ✅ 42 repos discovered (authenticated) |
| 2 | Clone manager, stack profile, Docker sandbox, scanners, findings, coverage | ✅ pilots: Typing-Agent, fixture |
| 3 | AI router (Gemini/Groq/Ollama), quota groups, keyring keys, benchmark | ✅ Ollama live; cloud keys optional |
| 4 | AI patch (search/replace), sandbox verification, rollback | ✅ |
| 5 | Policy-gated GitHub writer (Git Data API), branches, commits, PRs | ✅ fixture PR #1 |
| 6 | Risk classifier + merge gate (SHA pinning, file/line match, CI, mergeability) | ✅ fixture PR #1 merged |
| 7 | Project creator (ideas, scoring, name check, sanitised templates, weekly cap) | ✅ tested against fake GitHub |
| 8 | 3D command center per `MOTION_VFX_STANDARD.md` | ✅ 10 UI gates green |
| 9 | Durable job queue, worker, daily cycle, STOP file, Task Scheduler, Actions | ✅ |
| 10 | E2E on fixture, docs, final verification | ✅ |

## Evidence (2026-12-06)

- **Discovery:** 43 repositories (42 + the fixture), authenticated via `gh`, read-only.
- **Pilot scan, Typing-Agent:** ruff, bandit and pip-audit ran (37 smells); the project dependency
  install (PySide6/opencv/evdev) hit the 900 s limit, so only pytest was skipped. Result: status
  `partial`, coverage 0.75. Old findings are never closed by a partial scan.
- **Fixture end to end** (`nexus fixture e2e`):
  1. Created the private `nexus-sandbox-fixture` and seeded an undefined-name bug with a failing test.
  2. Scan: health 92, three findings.
  3. Local `qwen3:4b` produced a search/replace fix; the sandbox re-run showed the target gone and
     nothing new; risk `low`.
  4. Opened PR #1. The gate waited for a third-party check (GitGuardian), then squash-merged pinned to
     the verified SHA and deleted the branch.
  5. Rescan: health 100, 0 findings.
- **Tests:**
  - Backend: 143 passed (ruff and pyright clean).
  - Dashboard: 9 unit tests, 23 Playwright gate tests (2 consecutive green runs), and the GPU
    frame-time gate (p95 16.8 ms at tier `medium` on the RTX A2000).

## Known limits

- The procedural avatar is stylised. A realistic avatar needs a licensed GLB at
  `apps/dashboard/public/models/avatar.glb` (clips named after states: idle, scanning, repairing…),
  then a rebuild.
- Visual-regression baselines are Windows-specific. CI runs lint, types, unit tests and the build;
  the browser gates run locally.
- Small local models sometimes need the second attempt (verification feedback is fed back). Cloud
  models are used only for repositories in `NEXUS_CLOUD_AI_ALLOWED_REPOS`.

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

## Phase 2 — original plan (done)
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
