# NEXUS AI — Data Model

Storage: SQLite at `data/database/nexus.db` (WAL mode), accessed through SQLAlchemy 2.0.
Schema upgrades are additive only: new nullable columns are added automatically on start;
anything else (drops, renames, NOT NULL) requires an explicit migration.
Every mutating action also writes an `audit_logs` row.

## 1. Implemented in Phase 1

### `repositories`
One row per repository ever seen. Never deleted — a repository that disappears is marked
`access_status = 'missing'` so history and relationships survive.

| Column | Notes |
|---|---|
| `id` (PK) | GitHub's numeric repository id (stable across renames) |
| `full_name` (unique), `name`, `owner`, `html_url`, `description`, `homepage`, `topics` (JSON) | |
| `visibility`, `is_private`, `is_fork`, `is_archived`, `is_disabled`, `is_template` | |
| `default_branch`, `primary_language`, `size_kb`, `stargazers` | |
| `open_issues` | Issues only (GitHub's count minus open PRs, when PRs are known) |
| `open_pr_count`, `branch_count`, `workflow_count` | Enrichment; NULL = not yet known |
| `default_branch_protected` | From `GET /repos/:o/:r/branches/:branch` (`protected` flag) |
| `last_commit_sha`, `last_commit_at`, `last_commit_message` | Tip of default branch |
| `pushed_at`, `github_created_at`, `github_updated_at` | |
| `can_push`, `can_admin` | NULL when unknown (anonymous mode) → treated as read-only |
| `stack_signals` (JSON) | `dep:*`, `file:*`, `dir:*`, `manifest:*` from the file tree + up to 4 manifests; NULL = not scanned |
| `category`, `category_confidence`, `category_reasons` (JSON) | Deterministic rules (dependencies > languages by share > name keywords) |
| `category_tags` (JSON) | Secondary categories for multi-stack repos (e.g. 3D app with a FastAPI backend) |
| `operational_class`, `operational_reasons` (JSON) | active_development, stable_production, experimental, archived, read_only, restricted, nexus_created |
| `classification_override` | Owner override; wins over the computed class |
| `access_status` | `accessible` or `missing` |
| `enrichment_status`, `enriched_at` | `pending` / `complete` / `failed` |
| `first_seen_at`, `last_seen_at` | |

### `repository_languages`
`(repository_id, language)` → `bytes`. Replaced on each enrichment.

### `discovery_runs`
`id, started_at, finished_at, status (running|succeeded|failed), auth_mode, scope
(authenticated_all|public_only), login, repos_seen, repos_new, repos_missing, repos_enriched,
api_calls, rate_limit_remaining, error`.

### `audit_logs`
`id, created_at, actor, action, target, details (JSON, redacted), prev_hash, hash`.
`hash = sha256(prev_hash ‖ canonical_json(created_at, actor, action, target, details))`.

## 1a. Autonomy (implemented)

| Table | Purpose |
|---|---|
| `repository_policies` | per-repository autonomy policy: mode, operation overrides (deny/approval), auto-repair categories, risk and size limits, PRs per day, rollback; every field nullable = inherit |
| `approvals` | kind (`open_pr`/`merge`/`create_repo`), repository, subject id/key, **pin** (diff hash, head SHA or repository name), risk, status (pending/approved/rejected/expired/executed/failed), decision, reason, expiry, result |
| `repair_jobs.patch` | verified file contents so an approved proposal is published exactly as verified |
| `system_state` keys `autonomy.*` | global limit, default mode, global overrides, mode before the kill switch |

New tables are created on start-up and the new column is added by the additive upgrade in
`db/session.py`; nothing existing is rewritten. See `docs/AUTONOMY.md`.

## 1b. Multi-agent orchestration (implemented)

| Table | Purpose |
|---|---|
| `agent_goals` | one planned piece of work: kind (`repo_review`/`repair`), target, status, `active_key` (unique while active: no duplicate work), AI-call budget and use, deadline, cancel flag, summary |
| `agent_tasks` | one step owned by one role: status (waiting/ready/running/succeeded/failed/cancelled/skipped), dependencies, attempts, lease owner/expiry, timeout, resources, input, output, checkpoint |
| `agent_messages` | typed message (`nexus.agents.messages`): type, sender task/role, recipient, validated payload; unique `(goal_id, dedupe_key)` |
| `agent_locks` | exclusive resource (e.g. `clone:owner/repo`) held by a task until its lease expires |
| `repair_jobs.change_stats` | files/lines of the stored patch (used by the autonomy size limits) |

See `docs/AGENT_SYSTEM.md`.

## 1c. Long-term memory (implemented)

| Table | Purpose |
|---|---|
| `memory_entries` | kind, repository (null = global), title, content (secret-free), unique `content_hash`, `key` for single-valued facts, provenance (`source`, `source_ref`, `sources`), tags, `approved`, `seen_count`, `use_count`, float32 `embedding` + `embedding_model`, `superseded_by` + `correction_reason`, created/updated/last-used times |

See `docs/MEMORY_SYSTEM.md`.

## 1d. Agent chat (implemented)

| Table | Purpose |
|---|---|
| `chat_conversations` | title, `is_private` (once set, only the local model is used), created/updated |
| `chat_messages` | conversation (deleted with it), role (`user`/`assistant`), agent, status (pending/done/cancelled/error), text (redacted), why that agent, linked records and web sources (number, title, address, kind, date, excerpt read, whether the answer cites it), model used, proposed work, question answered |
| `self_updates` | one attempt to install a newer NEXUS: from and to commit, status, steps with times, error, who asked, process id and its start time |
| `self_problems` | one kind of crash in NEXUS's own code: exception, place, redacted message, count, first and last time, repair goal, dismissal with reason |

Both are new tables created on start-up; no existing table changes. See `docs/AGENT_CHAT.md`.

## 2. Planned (by phase)

| Phase | Tables |
|---|---|
| 2 | `repository_dependencies`, `repository_scans`, `scan_findings` (severity, confidence: confirmed/probable/smell/info), `repository_health` |
| 3 | `ai_provider_usage` (provider, model, key_slot, tokens, latency, outcome), `ai_benchmarks` |
| 4–5 | `agent_jobs` (state machine + checkpoint JSON), `agent_events`, `repository_tasks`, `patches`, `repository_commits`, `pull_requests` |
| 6 | `merge_decisions` (validated diff hash, head SHA, checks snapshot, decision, reasons) |
| 7 | `project_ideas`, `created_projects`, `project_roadmaps` |
| 9 | `daily_contributions`, `scheduler_runs` |
| 9 | `memory_documents` + FTS5 virtual table |

Relationship goal: scan → finding → task → job → patch → commit → PR → merge decision, all joinable.
