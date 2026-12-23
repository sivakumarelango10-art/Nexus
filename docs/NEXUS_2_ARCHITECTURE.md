# NEXUS 2.0 — Baseline & Target Architecture

> **Baseline:** `origin/main` at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53` (2026-12-21)  
> **Companion docs:** [NEXUS_2_VISION.md](NEXUS_2_VISION.md), [COMPUTER_CONTROL_SECURITY.md](COMPUTER_CONTROL_SECURITY.md), [CONTINUOUS_LEARNING.md](CONTINUOUS_LEARNING.md), [PRODUCTION_ACCEPTANCE.md](PRODUCTION_ACCEPTANCE.md), [UI_BUG_REGISTER.md](UI_BUG_REGISTER.md)

---

## 1. Current Baseline Architecture (Verified)

### 1.1 Backend Modules (`backend/nexus/`)

| Subsystem | Files | Current Responsibility | Key Gaps vs NEXUS 2.0 |
| --- | --- | --- | --- |
| **Agents** | `agents/{roles,workflows,messages,store,runtime}.py` | 10 specialist roles, 2 batch workflows (`repo_review`, `repair`), 10 top-level frozen Pydantic message types, durable SQLite queue/locks/budgets | No direct single-agent conversational mode, no `AUTO`/`MANUAL` chat dispatcher |
| **AI Routing** | `ai/{router,keys,models,structured,benchmark}.py`, `ai/providers/{base,adapters}.py` | Gemini, Groq, Ollama; privacy check (`cloud_ai_allowed_repos`); `redaction.redact()`; Credential Manager `keyring`; in-memory cooldowns | No streaming, no tool calling, no Sarvam provider, `cloud_ai_allowed_repos` case-sensitive, `exclude_models` soft-deferred, in-memory quota state lost across processes |
| **Memory** | `memory/{service,embeddings}.py` | 8 kinds, Ollama `nomic-embed-text` packed float32 BLOB, SHA-256 + cosine `0.97` dedup, hybrid scoring (`<=5000` rows brute-force scan), `superseded_by` corrections | No structured learning episodes, no dataset versioning/splits, brute-force Python cosine scan |
| **Research** | `agents/roles.py:242-300` | Local SQLite & memory lookup only | Zero external web/docs/CVE/advisory search or citation persistence |
| **Repair & GitHub** | `repair/{service,verification,merge_gate,generator,edits,improvements,test_validation,fixture}.py`, `github/{auth,client,discovery,protection,writer}.py` | Role-separated `READ`/`CLONE`/`WRITE` creds, Git Data API writer, live ruleset verification, schema v2 verification evidence, `OperationIntent` crash recovery, `verify_remote_push` | **P0/P1 fixed in M1:** `branch_push` bypassed `max_risk`/size/category limits; `tsconfig.vitest.json` missing from `_CONFIG_CANDIDATES`; `repair/service.py` is 3,301 lines |
| **Policy & Audit** | `core/policy/{autonomy,risk,write_policy}.py`, `autonomy/{approvals,control}.py`, `audit/__init__.py` | Mode 1–5 autonomy, risk tiers, SHA-256 chained `audit_logs` (`BEGIN IMMEDIATE` + trigger), 7 SQLite approval/intent triggers | Global mode defaults to `5` when unset; `control.py:60` uses `os.kill(pid, 0)` on Windows; SQLite-only trigger enforcement |
| **Execution** | `execution/{sandbox,process,docker_host,depcache}.py` | Docker-isolated scan/verify with env stripping, cancellation cleanup, dep cache | Host computer-control capability missing (intentionally separate from Docker sandbox) |
| **API** | `api/app.py` (1,069 lines) | 50 HTTP routes (30 GET incl. SSE `/api/events`, 20 POST; 0 WS); `X-Nexus-Token` on POST only | Zero auth on GET/SSE; no chat/stream/upload/WS proxy endpoints |
| **DB** | `db/{models,session,validators,backup}.py` | 22 SQLAlchemy tables, WAL + FK, `UTCDateTime`, online backup + restore drill | No Alembic/versioned migration engine (additive nullable columns only) |
| **Ops & Windows** | `ops/*`, `notify/*`, `orchestrator/*`, `scripts/windows/*` | Task Scheduler (`run_hidden.vbs`, mutex, catch-up), WinRT/SMTP/Telegram alerts, `daily_contribution`, `snapshot`, `doctor` | `diagnostics.py:182` disables keyring check; `integrations.py:29` wrong env name hint; `services.py:30-31` hardcoded host/port; no self-updater |

### 1.2 Dashboard (`apps/dashboard/`)

- Next.js `16.5.0`, React `19.3.1`, TypeScript `5.9.3`, custom CSS (`globals.css`, no Tailwind), Three.js/R3F 3D Command Centre, `motion`, Vitest `5.1.2` (4 logic test files), Playwright `1.65.2` + `@axe-core/playwright`.
- 10 active routes (`/`, `/notifications`, `/repositories`, `/tasks`, `/agents`, `/projects`, `/autonomy`, `/memory`, `/integrations`, `/security`) + `/providers` redirect.
- Server-side Next.js proxies keep `X-Nexus-Token` out of the browser (`src/app/api/[...path]/route.ts`, `src/app/control/*/route.ts`) with loopback/same-origin CSRF checks (`request-guard.ts`).
- CI (`.github/workflows/ci.yml`) runs backend (`ruff`, `pyright`, `pytest`) and dashboard (`lint`, `typecheck`, `test`, `build`), **but does not run Playwright E2E/a11y tests**.

### 1.3 Baseline Technical Debt & Security Risks

1. **Medium/high-risk `branch_push` bypass** (remediated in M1): `route_proposal()` and `push_feature_branch()` checked only `eff.operations["branch_push"]` without enforcing `max_risk`, `max_files`, `max_lines`, or `repair_categories`; `"branch_push"` was missing from `APPROVAL_KINDS`, `trg_approvals_insert_guard`, and `worker.h_approval`.
2. **Unauthenticated local GET/SSE endpoints**: `require_token()` guards POST only; any local process on the host can read diffs, repo names, memory, and diagnostics. (Target: optional/enforced loopback session token before exposing any remote tunnel or computer-control endpoints.)
3. **No versioned DB migration tool**: Adding `NOT NULL` columns, changing constraints, or supporting Postgres requires introducing Alembic (or a versioned SQLite migration runner) before M4+ schema growth.
4. **Windows `os.kill(pid, 0)` bug** (`autonomy/control.py:60`): Should reuse `orchestrator/cycle.py`'s Win32 `OpenProcess` liveness check.
5. **Keyring blind spot & doc typo**: `ops/diagnostics.py:182` passes `use_keyring=False`; `ops/integrations.py:29` cites `GEMINI_API_KEY_1` instead of `GEMINI_API_KEY_01`.
6. **Monolithic files**: `repair/service.py` (3,301 lines) and `api/app.py` (1,069 lines) should be decomposed cleanly when introducing new routers (`api/routes/chat.py`, `voice.py`, `research.py`, `computer.py`, `learning.py`, `updater.py`).
7. **In-memory quota state & soft model exclusion**: `QuotaManager` cooldowns are per-process; `exclude_models` defers rather than hard-blocks during "independent" review.
8. **Stray directory**: `C%3A\` exists at repo root (observed during baseline listing; verify and clean up in M3).
9. **Case-sensitive `cloud_ai_allowed_repos`** (`ai/router.py:184`): Normalize repo names to lowercase like `write_scope`/`scan_scope`.
10. **Default global mode `5`** (`core/policy/autonomy.py:285`): Change unset fallback to safe `2` (`analyze`) or `1` (`observe`) in M3 (while preserving explicit owner DB settings).
11. **Stale server process risk**: Pulling code updates on disk does not reload long-running `nexus serve` (PID lifecycle note in `PRODUCTION_ACCEPTANCE.md`).

---

## 2. Target NEXUS 2.0 Architecture

```mermaid
flowchart TB
    UI["Next.js Dashboard (/chat, /agents, /autonomy, ...)"]
    Proxy["Next.js Same-Origin Proxies (CSRF + X-Nexus-Token + WS Proxy)"]
    API["FastAPI Backend (REST + SSE + WS Proxies)"]

    subgraph Core["Existing Hardened Core (Preserved)"]
        Policy["WritePolicy + Autonomy + Risk + STOP"]
        Audit["Hash-Chained AuditLog (BEGIN IMMEDIATE + Trigger)"]
        Approvals["Approvals + OperationIntent State Machine"]
        Agents["10-Agent Durable Runtime + Typed AgentMessages"]
        Sandbox["Docker Sandbox (Isolated Repos)"]
        GH["Role-Isolated GitHub Read/Clone/Write"]
    end

    subgraph New["NEXUS 2.0 Additive Subsystems"]
        Chat["Chat Service & Intent Dispatcher (AUTO / MANUAL)"]
        Voice["Sarvam Voice Proxy (Saaras v4 WS, 105B, Bulbul v4 Flash WS)"]
        Research["External Research & Citation Store (SSRF + Injection Guard)"]
        Computer["Windows Computer-Control Service (Capability + Confirmation)"]
        Learning["Learning Episodes, Scrubbing, Splits & Eval Harness"]
        Updater["Maintenance Scheduler & Isolated Staging Self-Updater"]
    end

    UI <--> Proxy <--> API
    API --> Chat & Voice & Research & Computer & Learning & Updater
    Chat --> Agents
    Chat --> Policy
    Voice --> Chat
    Research --> Agents
    Computer --> Policy & Approvals & Audit
    Learning --> Agents
    Updater --> Policy & Audit
    Agents --> Sandbox & GH & Policy & Approvals & Audit
```

### 2.1 Database Separation & Migration Strategy

To prevent conflating internal workflow artifacts with user-facing conversations or unverified outputs:

- **Internal agent workflows** remain in `agent_goals`, `agent_tasks`, `agent_messages`, `agent_locks`.
- **Conversational chat (M4)** gets separate tables:
  - `chat_conversations` (`id`, `owner_id`, `title`, `mode` [`auto`|`manual`], `selected_agent`, `repository_scope`, `context_summary`, `archived`, `created_at`, `updated_at`)
  - `chat_messages` (`id`, `conversation_id`, `role` [`user`|`assistant`|`system`], `agent_role`, `status` [`streaming`|`done`|`cancelled`|`error`], `content`, `route_json`, `citations_json`, `model_info_json`, `reply_to_id`, `created_at`)
  - `chat_attachments` (`id`, `conversation_id`, `message_id`, `filename`, `safe_path`, `mime_type`, `size_bytes`, `sha256`, `scan_status`, `created_at`)
  - `chat_tool_executions` (`id`, `message_id`, `tool_name`, `status`, `summary`, `args_redacted_json`, `result_redacted_json`, `approval_id`, `started_at`, `finished_at`)
  - *Built 2026-12-22, first part:* `chat_conversations` and `chat_messages`, with fewer columns
    than sketched here ([DATA_MODEL §1d](DATA_MODEL.md)). Attachments, tool executions and token
    streaming are not built. The tables are purely additive, so Alembic was not introduced for them.
- **Research evidence (M5)**: `research_sources` & `research_claims` (URL, title, accessed_at, published_at, excerpt, claim, confidence, trust_tier, issue_link, conflict_group).
  - *Built 2026-12-22, first part:* sources are stored with the chat answer
    ([RESEARCH](RESEARCH.md)); separate claim records are not built.
- **Computer-control audit (M7)**: `computer_actions` (capability, target, confirmation_approval_id, status, stdout/stderr redacted refs, started_at, finished_at).
- **Continuous learning (M8)**: `learning_episodes`, `learning_datasets`, `learning_eval_runs`, `model_registry` (see [CONTINUOUS_LEARNING.md](CONTINUOUS_LEARNING.md)).
- **Migrations**: Adopt **Alembic** (with baseline revision stamped against existing 22-table SQLite schema) before M4 so every future table/constraint change is versioned, reversible where safe, and tested against copies of the production schema.

### 2.2 Chat Dispatcher & Agent Selection Contract (M4)

- **`AUTO` mode:** Classifier inspects user intent, active repository context, and attachments, producing a validated structured route:
  ```json
  {
    "mode": "auto",
    "agent": "developer",
    "intent": "explain_code",
    "confidence": 0.91,
    "required_context": ["repository:storeside", "file:apps/api/eslint.config.mjs"],
    "delegation_plan": ["research", "developer"]
  }
  ```
  Multi-agent requests route through `manager` as orchestrator; single-specialist questions answer directly **without** creating a repository repair workflow.
- **`MANUAL` mode:** Bypasses intent routing entirely; `selected_agent` (one of the 10 registry roles) is **never overridden**.
- Streaming protocol: `POST /api/chat/conversations/{id}/messages/stream` emitting SSE events (`route`, `token`, `agent_activity`, `tool_start`, `tool_end`, `citation`, `approval_required`, `done`, `error`), cancellable via `AbortController` + server-side `POST .../cancel`.
- File attachments: MIME & extension allowlist, size cap, magic-byte validation, SHA-256 hash, stored outside web-served directories, secret-scanned, never executed.

### 2.3 Sarvam Voice Architecture (M6)

*Built 2026-12-22, first part ([VOICE](VOICE.md)):* one REST request per recording and per spoken
part, in `backend/nexus/voice/`. The WebSocket streaming, speaker and language selectors and Sarvam
chat models described below are not built.

Dedicated adapter module `backend/nexus/ai/providers/sarvam.py` + backend proxy `backend/nexus/api/routes/voice.py`:

- **Credential**: `SARVAM_API_KEY` loaded via existing `backend/nexus/ai/keys.py` (`env` → Windows Credential Manager `nexus-ai`). Never returned to browsers, logged, stored in chat history, or forwarded to child sandboxes.
- **Endpoints (all same-origin via NEXUS proxy)**:
  - `WS /api/voice/stt`: proxies to Sarvam **Saaras v4** realtime STT WebSocket with voice-activity detection (VAD), partial transcripts, and clean barge-in/cancel.
  - `WS /api/voice/tts`: proxies to Sarvam **bulbul:v4-flash** streaming TTS WebSocket with configurable `speaker` and `language`.
  - Chat routing integrates `sarvam-105b-conversations` (conversational latency) and `sarvam-105b` (eligible higher-complexity reasoning) strictly through `AIRouter` so `cloud_ai_allowed_repos` privacy gates and `redaction.redact()` apply uniformly! Private repository code **never** leaves the machine unless explicitly authorized.
- **Voice-data retention & consent**:
  - Raw audio streams pass through memory only and are **not persisted to disk or database** by default (transcript text is persisted only in `chat_messages` when the user sends a turn, matching text chat).
  - First-use microphone consent prompt documents external Sarvam processing before opening any STT/TTS WebSocket.
  - Explicit text/voice toggle, speaker selector, language selector, stop/interrupt playback control, and connection-loss recovery.
  - Unit/integration tests use mock WebSocket transports; live Sarvam API tests run only after the owner supplies `SARVAM_API_KEY` via Credential Manager.

### 2.4 External Research Engine (M5)

Dedicated module `backend/nexus/research/`:
- Pluggable search & source adapters (official docs, GitHub releases/issues via `READ` token, OSV/NVD advisories, changelogs, technical publications).
- SSRF guard blocking loopback/RFC1918/link-local/metadata IPs, redirecting schemes other than `http`/`https`, and enforcing response size/time limits.
- Trust classification (`official`, `primary_repo`, `advisory_db`, `community`, `unknown`) and prompt-injection isolation (HTML stripped to plain text inside untrusted data tags; imperative instructions ignored).
- Output schema cleanly separates `verified_facts`, `conflicting_sources`, `hypotheses`, and `recommendations`, each linked to URL, title, `accessed_at`, `published_at`, excerpt, claim, and confidence.

### 2.5 Maintenance Scheduler & Safe Self-Updater (M9)

- **Repository maintenance scheduler**: extends `orchestrator/cycle.py` to detect new issues, dependency/advisory changes, and CI regressions → research → rank by severity & confidence → prepare isolated repair → verify → request reviewer approval → push eligible feature branch → verify remote commit → notify. Keeps `auto_merge=false` on real repositories.
- **NEXUS self-updater** (`backend/nexus/updater/`):
  1. Discover trusted signed release tags/artifacts.
  2. Verify provenance & SHA-256 checksums.
  3. Create verified online SQLite backup (`db/backup.py`).
  4. Prepare isolated staging installation (never overwrites active running directory or `main`).
  5. Run migrations + smoke/unit tests + API/dashboard health checks against staging port.
  6. Switch launcher target atomically and verify post-switch health.
  7. Roll back automatically (code + DB backup if migration failed) if any verification fails.

  As built ([SELF_CARE](SELF_CARE.md)): the source is the newest signed commit of the default branch
  with passed checks instead of a release tag, and the switch replaces the folders of the one
  installation instead of a launcher target. The repository maintenance scheduler above is not
  built; the nightly cycle keeps scanning as before.

### 2.6 Security Boundaries Summary

| Boundary | Enforcement Mechanism |
| --- | --- |
| Emergency `STOP` | Checked before repo writes, scans, agent runs, computer actions, maintenance, updates |
| GitHub Tokens | 3 distinct Credential Manager roles (`READ`, `CLONE`, `WRITE`); stripped from Docker/git/notify subprocesses |
| Risk-Gated Branch Push (M1) | `decide_branch_push()` enforces `max_risk`/`max_files`/`max_lines`/`categories`; requires one-time human `branch_push` approval pinned to `diff_hash`/`base_sha`/`branch`/`job_id`; defense-in-depth inside `GitHubWriter.commit_files()` |
| Sarvam Key | Server-only Credential Manager slot; same-origin WS proxy; redacted from logs/audit |
| Private Code Privacy | `AIRouter.cloud_allowed()` enforced on Gemini, Groq, and Sarvam; private fine-tuning export denied without explicit opt-in |
| Windows Host Actions | Separate policy check + confirmation gate + `STOP` cancellation (see [COMPUTER_CONTROL_SECURITY.md](COMPUTER_CONTROL_SECURITY.md)) |
