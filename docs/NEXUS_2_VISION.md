# NEXUS 2.0 — Vision & Transformation Roadmap

> **Baseline:** `origin/main` at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53` (2026-12-21)  
> **Status:** Baseline audit complete; engineering delivered milestone by milestone via separate feature branches and PRs.

## 1. Mission

Transform **NEXUS AI** from an autonomous repository-scanning and repair platform into a **production-grade personal AI software engineering workspace** that combines:

1. **Autonomous software engineering & maintenance** — reliable defect discovery, isolated repair, sandbox verification, independent review, remote verification, and human-gated pull requests/merges.
2. **Natural-language chat with all 10 specialist agents** — dedicated `/chat` workspace with persistent conversations, streaming, citations, code actions, file attachments, and both `AUTO` intent routing and strict `MANUAL` specialist selection.
3. **Sarvam-powered voice interaction** — same-origin backend proxy to Sarvam (`Saaras v4` realtime STT WebSocket with VAD/partials, `sarvam-105b-conversations` / `sarvam-105b` eligible reasoning chat, and `bulbul:v4-flash` streaming WebSocket TTS) with interruption, speaker/language selection, and zero credential exposure to browsers.
4. **Grounded external technical research** — official docs, GitHub releases/issues, CVE/security advisories, changelogs, and engineering publications with structured citations, source trust tiers, and prompt-injection defenses.
5. **Controlled Windows computer, browser, and terminal automation** — capability-scoped, policy-checked, cancellable, and audited automation that never executes untrusted repository/webpage text as host commands and halts immediately on NEXUS `STOP`.
6. **Continuous learning & specialist fine-tuning** — provenance-backed learning episodes (starting with Developer), secret/PII scrubbing, versioned train/val/test splits, held-out benchmarks, SFT/DPO before RL, and safe fallback/rollback.
7. **Automatic issue maintenance & safe self-updating** — scheduled discovery/triage/repair for repositories plus an isolated, backup-first, health-gated staging updater for NEXUS itself with automatic rollback.
8. **Polished, responsive, accessible dashboard** — every interactive control performs a real action, zero hidden error feedback, consistent tokens, and automated Playwright/axe verification in CI.

## 2. What Already Works (Baseline Inventory)

Verified directly in `F:\Nexus` at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53`:

- **10-agent durable runtime** (`backend/nexus/agents/`): `Manager`, `Research`, `Analyst`, `Architect`, `Security`, `Developer`, `Tester`, `Reviewer`, `DevOps`, `Documentation`; frozen Pydantic typed messages (`messages.py`, 10 top-level types); SQLite-backed durable store (`store.py`) with CAS claiming, resource locks, AI call budgets, deadlines, and cooperative cancellation.
- **Multi-provider AI router** (`backend/nexus/ai/`): Gemini (`gemini-2.5-pro`/`flash`), Groq (`llama-3.3-70b-versatile`/`llama-3.1-8b-instant`), local Ollama (`qwen3:4b`, `nomic-embed-text`), redaction before dispatch, private-repo allowlist (`cloud_ai_allowed_repos`), cooldown/circuit breaker, Windows Credential Manager slot storage (`keyring`).
- **Role-isolated GitHub security** (`backend/nexus/github/`): strict separation of `NEXUS_GITHUB_READ_TOKEN`, `NEXUS_GITHUB_CLONE_TOKEN`, and `NEXUS_GITHUB_TOKEN` (no fallback to `gh auth token`/`GH_TOKEN`/`GITHUB_TOKEN`); Git Data API writer (`force: false`, never deletes repos, never edits branch protection); live ruleset/protection verification (`protection.py`).
- **Hardened approval & audit core** (`backend/nexus/autonomy/`, `backend/nexus/audit/`, `backend/nexus/db/session.py`): SHA-256 hash-chained `audit_logs` with `BEGIN IMMEDIATE` + SQLite `trg_audit_logs_chain_guard`; atomic approval claims with `OperationIntent` crash reconciliation and 7 SQLite immutability/lifecycle triggers; Mode 1–5 autonomy matrix; emergency `STOP` file.
- **Sandboxed execution** (`backend/nexus/execution/`): Docker-isolated Python, Node/TS/Next.js, and Java/Maven scanning and verification with offline post-install checks, dependency cache, cancellation cleanup, and schema v2 `VerificationEvidence`.
- **Operations & Dashboard** (`backend/nexus/ops/`, `notify/`, `orchestrator/`, `apps/dashboard/`): Windows Task Scheduler integration (`run_hidden.vbs`, mutex wrapper, power/network catch-up), online SQLite backups + restore drill, WinRT/SMTP/Telegram notifications, Next.js 16 + React 19 + Three.js 3D Command Centre dashboard across 10 active routes + `/providers` redirect.

## 3. Non-Negotiable Safety Principles

1. **Emergency `STOP` dominates everything** — halts repository writes, agent runs, computer-control actions, maintenance cycles, and self-updates.
2. **Real repositories never auto-merge and never bypass human approval** for pull requests, merges, or risk-ceiling-exceeding branch pushes.
3. **Private source code stays local by default** — cloud LLM routing (including Sarvam chat), external research queries, and fine-tuning exports require explicit repo-level authorization and secret/PII scrubbing.
4. **Untrusted content is never executable** — repo files, issues, PR comments, and web pages are strictly delimited data, never host or tool instructions.
5. **Credentials never reach browsers, child sandboxes, logs, audit rows, chat history, or training sets.**
6. **No dummy UI, no fabricated verification** — every feature ships behind real backend APIs, automated tests, and honest limitation reporting.

## 4. Prioritized Milestone Plan & Dependencies

Each milestone lives on its own branch/worktree, receives its own PR, passes CI + security review, and waits for owner review before merging.

| Milestone | Scope | Depends On | Key Deliverables | Status |
| --- | --- | --- | --- | --- |
| **M0 — Baseline & Docs** | Full backend/dashboard audit, architecture & security specs, UI bug register | `origin/main` `6ffe449` | `docs/NEXUS_2_*.md`, `docs/PRODUCTION_ACCEPTANCE.md`, `docs/COMPUTER_CONTROL_SECURITY.md`, `docs/CONTINUOUS_LEARNING.md`, `docs/UI_BUG_REGISTER.md` | **In review (PR)** |
| **M1 — Production Blockers (Section B)** | Medium-risk `branch_push` one-time human approval gate (closing `max_risk` bypass across policy, DB trigger, `GitHubWriter`, `repair/service`, `worker`, API) + `tsconfig.vitest.json` in `generator.py` | `origin/main` `6ffe449` | Code + trigger update + regression tests (`test_medium_risk_branch_push_gate.py`) | **In review (PR)** |
| **M2 — First Live Autonomous Pilot** | Owner-authorized `STOP` lift + API restart + Storeside `discover`/`scan` (`9a6932ab`) + real `eslint` / `outside-tsconfig` repair + human-approved branch push & PR + remote verification | M1 merged + **explicit owner authorization** | Verified remote branch commit & human-reviewed PR on `storeside` | Blocked on owner auth |
| **M3 — Tech Debt & UI P1 Fixes** | Fix `control/autonomy` missing `branch_push`, Agent Messages `.row` clipping, visible `.control-error` banners, silent error swallows, `control.py` Windows `_pid_alive`, `diagnostics.py` keyring check, `cloud_ai_allowed_repos` lowercasing, `gates.spec.ts` drift, CI Playwright smoke | M0 | Focused backend & dashboard bugfix PRs | **Partly built, in review (PR)**: the dashboard fixes ([UI_BUG_REGISTER](UI_BUG_REGISTER.md)) and the three backend fixes (`_pid_alive`, keyring check, `cloud_ai_allowed_repos`). Not built: the CI Playwright smoke |
| **M4 — Conversational AI Workspace (`/chat`)** | Dedicated `chat_conversations`, `chat_messages`, `chat_attachments`, `chat_tool_calls` tables; `AUTO` intent router + strict `MANUAL` agent override across all 10 agents; SSE token/event streaming, retry/cancel, syntax-highlighted code + copy/apply-patch actions; validated file uploads; Next.js `/chat` route & nav | M3 | Backend chat service + API/SSE + `/chat` UI + unit/Playwright tests | **Partly built, in review (PR)**: routing, agent choice, history, stop and retry. Not built: streaming, uploads, patch actions ([AGENT_CHAT](AGENT_CHAT.md)) |
| **M5 — Grounded Web Research & Citations** | External research provider adapter (allowlisted/SSRF-guarded fetcher, official docs/GitHub/OSV/NVD), trust classification, prompt-injection sanitizer, persistent citation records, `Research` agent upgrade distinguishing verified facts / conflicts / hypotheses / recommendations | M4 (surfaces citations in `/chat` & repairs) | `nexus.research` module + DB tables + mock & injection tests | **Partly built, in review (PR)**: chat answers with cited sources (OSV, PyPI, npm, linked pages, optional Tavily search). Not built: sources in repairs, NVD, GitHub issue search, separate claim records ([RESEARCH](RESEARCH.md)) |
| **M6 — Sarvam Voice Integration** | `nexus.ai.providers.sarvam` adapter (`Saaras v4` WS STT w/ VAD & partials, `sarvam-105b-conversations` & `sarvam-105b` gated chat, `bulbul:v4-flash` WS TTS); same-origin backend WS proxy; Credential Manager `SARVAM_API_KEY`; `/chat` mic/playback/interrupt/mode/speaker/language controls; consent & retention doc | M4 | Backend proxy + Sarvam adapter + `/chat` voice UI + mock WS tests | **Partly built, in review (PR)**: speak a message, read answers aloud. Not built: live streaming, Sarvam chat models ([VOICE](VOICE.md)) |
| **M7 — Windows Computer-Control Service** | Capability-scoped Windows automation module (fs in approved workspaces, sandboxed terminal, Playwright/browser nav, screenshots, UIA mouse/keyboard, app/process inspection); mandatory pre-side-effect policy engine & confirmation prompts; `STOP` cancellation; full audit trail | M3, M4 (surfaces approvals/timeline in `/chat`) | `nexus.computer` service + policy + confirmation API/UI + security tests | Planned |
| **M8 — Continuous Learning & Evaluation** | Structured learning episodes (separate verified vs unverified); secret/PII scrubbing; versioned datasets & train/val/test splits; held-out Developer repair benchmark; SFT/DPO prep & eval comparison harness; adapter registry & rollback | M2 (real verified episodes), M5 | `nexus.learning` module + DB tables + eval CLI/API + provenance tests | Planned |
| **M9 — Maintenance Scheduler & Safe Self-Updater** | Scheduled issue/CVE/CI-regression discovery & repair pipeline; isolated NEXUS release updater (trusted provenance/hash verification, DB backup, staging dir, migrations + tests, health gate, atomic switch & automatic rollback) | M1, M2, M5 | `nexus.maintenance` + `nexus.updater` + failure-injection rollback tests | **Partly built, in review (PR)**: updater with rollback, fixes for NEXUS's own crashes. Not built: scheduled discovery of issues, CVEs and CI regressions for other repositories beyond the nightly scans ([SELF_CARE](SELF_CARE.md)) |
| **M10 — Dashboard Polish & Specialist Fine-Tuning** | Remaining P2/P3 UI polish, consolidated CSS tokens, `/projects` triggers, `/api/fleet` & job-cancel UI, font stabilization for cross-OS snapshots, Developer SFT/DPO pilot & rollback drill | M3–M9 | UI polish PR + specialist model evaluation report | Planned |

## 5. Dependency Graph

```mermaid
flowchart LR
    M0["M0: Baseline & Docs"] --> M3["M3: P1 Tech Debt & UI Fixes"]
    M1["M1: Risk Gate & Context"] --> M2["M2: Live Storeside Pilot"]
    M3 --> M4["M4: /chat Workspace"]
    M4 --> M5["M5: Web Research & Citations"]
    M4 --> M6["M6: Sarvam Voice Proxy"]
    M3 --> M7["M7: Windows Computer Control"]
    M4 --> M7
    M2 --> M8["M8: Continuous Learning"]
    M5 --> M8
    M1 --> M9["M9: Maintenance & Self-Updater"]
    M2 --> M9
    M5 --> M9
    M8 --> M10["M10: Polish & Model Training"]
    M9 --> M10
    M6 --> M10
    M7 --> M10
```
