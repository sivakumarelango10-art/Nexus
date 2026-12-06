# NEXUS AI — Architecture

## 1. Shape: a modular monolith

One Python process (`nexus`, FastAPI) owns the database, policy engine, job queue and all agents.
One Next.js app (Phase 8) renders the command center and talks to the backend over HTTP + WebSocket.
Untrusted repository code only ever runs inside short-lived Docker containers (Phase 2+).

Why: a single owner of state makes the safety rules enforceable in one place, keeps debugging simple
on a laptop, and costs nothing to host. Module boundaries are kept strict so pieces can be split out
later if a measured need appears.

## 2. Module dependency diagram

Arrows mean "imports / calls". Nothing may import upward; `policy` and `audit` are leaves every
mutating path must pass through.

```mermaid
graph TD
  API[api: FastAPI routes + WS] --> ORCH[core.orchestrator]
  CLI[cli] --> INV
  API --> INV[inventory]
  ORCH --> AGENTS[agents: manager, architect, developer, tester, reviewer, security, github-ops, project-creator]
  AGENTS --> AI[ai.router]
  AGENTS --> INTEL[intelligence: detection, scanners, prioritisation]
  AGENTS --> REPAIR[repair: patch, validate, rollback]
  AGENTS --> GHW[github: write ops - Phase 5+]
  INV --> GHR[github: read-only client]
  INV --> CAT[intelligence.categorize]
  INTEL --> SANDBOX[execution.sandbox - Docker]
  REPAIR --> SANDBOX
  AI --> PROV[providers: gemini / groq / ollama]
  GHW --> POLICY[core.policy - deterministic]
  REPAIR --> POLICY
  SANDBOX --> POLICY
  INV --> DB[(SQLite)]
  ORCH --> DB
  POLICY --> AUDIT[audit: hash-chained log]
  INV --> AUDIT
  AUDIT --> DB
```

## 3. Service interaction (target, Phase 9)

```mermaid
sequenceDiagram
  participant GA as GitHub Actions (cloud, scheduled)
  participant GH as GitHub API
  participant W as Local worker (F:\Nexus)
  participant S as Docker sandbox
  participant AI as AI router (Ollama / Gemini / Groq)
  participant UI as 3D command center

  GA->>GH: refresh public metadata snapshot (cheap, no secrets)
  W->>GH: authenticated discovery (gh token / GitHub App)
  W->>W: prioritise tasks, claim job (SQLite queue)
  W->>S: clone into isolated copy, run baseline build/tests
  S-->>W: results (exit codes, logs - redacted)
  W->>AI: analyse failure (secrets stripped from prompt)
  AI-->>W: candidate patch
  W->>S: apply + verify (tests, lint, types, gitleaks)
  W->>GH: branch, commit, PR (policy-gated)
  W-->>UI: job events over WebSocket (state drives avatar)
```

## 4. Job lifecycle (transactional)

```mermaid
stateDiagram-v2
  [*] --> JOB_CREATED
  JOB_CREATED --> REPOSITORY_VERIFIED
  REPOSITORY_VERIFIED --> BASELINE_RECORDED
  BASELINE_RECORDED --> BRANCH_CREATED
  BRANCH_CREATED --> PATCH_GENERATED
  PATCH_GENERATED --> PATCH_TESTED
  PATCH_TESTED --> SECURITY_CHECKED
  SECURITY_CHECKED --> COMMIT_CREATED
  COMMIT_CREATED --> PULL_REQUEST_OPENED
  PULL_REQUEST_OPENED --> MERGE_ELIGIBILITY_CHECKED
  MERGE_ELIGIBILITY_CHECKED --> COMPLETED
  MERGE_ELIGIBILITY_CHECKED --> BLOCKED
  PATCH_TESTED --> ROLLED_BACK: tests fail
  SECURITY_CHECKED --> ROLLED_BACK: finding
  ROLLED_BACK --> [*]
  COMPLETED --> [*]
  BLOCKED --> [*]
```

Every transition is persisted with a checkpoint before the next side effect, so a crash resumes from
the last durable state (idempotent steps keyed by job id).

## 5. Execution workflow for Phase 1 (implemented)

```mermaid
flowchart LR
  A[resolve credential\nenv → gh auth token → anonymous] --> B[verify login == owner]
  B --> C[list repos, paginated\n/user/repos or /users/:owner/repos]
  C --> D[upsert + categorise + classify]
  D --> E[mark missing repos\nonly within observed scope]
  E --> F[enrich within rate budget\nlanguages, default branch, counts]
  F --> G[(SQLite)]
  D --> H[audit chain]
  E --> H
```

## 6. Directory layout (actual)

```
F:\Nexus
├── backend/nexus/          Python package (import name `nexus`)
│   ├── api/                FastAPI app + routes
│   ├── audit/              hash-chained audit log
│   ├── db/                 SQLAlchemy models + session
│   ├── github/             auth resolution, read-only client, discovery
│   ├── intelligence/       categorisation + operational classification
│   ├── inventory/          discovery run orchestration
│   ├── cli.py · config.py · logging_setup.py · redaction.py
├── tests/unit · tests/integration
├── docs/                   this documentation set
├── data/                   (git-ignored) database, logs, reports
└── workspace/              (git-ignored, Phase 2+) isolated repository clones
```

The longer target tree in the master specification is grown phase by phase; empty folders are not
pre-created (see `DECISION_LOG.md` ADR-003).
