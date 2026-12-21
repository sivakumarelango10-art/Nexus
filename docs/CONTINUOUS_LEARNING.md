# NEXUS 2.0 — Continuous Learning & Specialist Model Training

> **Milestone:** M8 (infrastructure & evaluation) and M10 (Developer SFT/DPO pilot)  
> **Baseline:** `origin/main` at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53` (currently only episodic `memory_entries` RAG + `failed_solutions` prompt injection exist).

---

## 1. Learning Episode Schema

Extend the existing memory system (`backend/nexus/memory/`) with structured `learning_episodes` records without polluting user-approved `memory_entries`. Each episode captures:

- **Task & repo context:** `episode_id`, `repository` (normalized lowercase), `repo_visibility` (`private`|`public`), `base_sha`, `finding_id`, `category`, `language_stack`, `task_kind` (`repair`|`improvement`|`chat_fix`), `source_env` (`production`|`sandbox_fixture`|`fake_remote_test`).
- **Model & agent versions:** `agent_role`, `provider`, `model_id`, `adapter_version`, `prompt_version`, `nexus_commit_sha`.
- **Evidence & reasoning:** `research_source_ids`, `diagnosis`, `patch_diff`, `diff_hash`, `files_changed`, `lines_changed`.
- **Verification & outcomes:** `verification_schema_v2`, `tests_passed`, `review_verdict`, `review_findings`, `retry_history`, `remote_verified` (`bool`), `remote_commit_sha`, `human_decision` (`accepted`|`rejected`|`pending`|`none`), `human_reason`.
- **Provenance tag:** `provenance_class`:
  - `verified_production` — real repo + sandbox pass + reviewer pass + `remote_verified=true` (and human decision recorded when available).
  - `verified_negative` — real failed attempt, rejected review, or human rejection (useful **only** as negative/preference data or failure-avoidance memory).
  - `unverified` — pending, interrupted, timed-out, or missing verification evidence.
  - `synthetic_test` — `FakeRemote` / unit-test / mocked run.

---

## 2. Strict Provenance & Privacy Gates

1. **Never train on unverified or simulated successes:**
   - Positive SFT examples **must** have `provenance_class == "verified_production"`, `remote_verified == true`, schema v2 verification pass, and `source_env == "production"`.
   - `FakeRemote` simulations and unverified outputs are hard-rejected by the dataset builder.
2. **Secret & PII removal (fail closed):**
   - Run `secrets_scan.RULES`, `redaction.redact()`, URL-credential regexes, email/phone/token scrubbers, and path anonymization across every field before export.
   - Any example still triggering a secret pattern is **quarantined/dropped** — never exported.
3. **Private repository privacy boundary:**
   - Private repository code **never** leaves the local host to an external training/fine-tuning API unless the owner grants explicit per-repository export consent recorded in `audit_logs`.
   - Default fine-tuning target is **local** (LoRA/QLoRA adapters against local Ollama-compatible base models) when hardware permits, or explicitly consented scrubbed datasets only.

---

## 3. Dataset Versioning, Splits & Evaluation

- **Immutable dataset versions:** `learning_datasets` (`dataset_version`, `created_at`, `filter_policy_json`, `sha256_manifest`, `episode_ids_hash`, `counts_by_class`).
- **Leak-free splits:** Split by **repository + finding fingerprint** (never random row split) into `train` / `validation` / `test` so duplicate issues or repo files never leak across train and held-out eval.
- **Held-out repair benchmarks:** Versioned suite extending `backend/nexus/ai/benchmark.py` beyond 3 tasks with real anonymized defect classes (Python pytest, TypeScript/ESLint/Vitest config, Next.js build, security fixes, negative-suppression checks).
- **Metrics tracked in `learning_eval_runs`:**
  - Anchor exact-match rate (did edits apply cleanly on attempt 1?)
  - Sandbox verification pass rate (zero new warnings/failures)
  - Anti-suppression & test-integrity pass rate
  - Diff minimality (files/lines vs baseline)
  - Human acceptance / rejection rate
  - Latency, tokens, and failure rate

---

## 4. Rollout Strategy (Developer Role First)

1. **Stage 1 — Data collection (M8):** Capture episodes passively across real repairs (starting with M2 Storeside pilot), build validator/scrubber/splitter, and publish comparison reports.
2. **Stage 2 — Supervised Fine-Tuning (SFT, M10):** Train a narrow **Developer** role adapter on verified production diffs + clean tool-use edits once enough high-quality episodes accumulate (and benchmark against the base model).
3. **Stage 3 — Preference Optimization (DPO/ORPO, M10+):** Pair human-accepted / verified repairs against rejected / suppression / failed-anchor attempts (`verified_negative`) to reduce retries and policy violations.
4. **Stage 4 — Reinforcement Learning (deferred):** Consider RL **only** after SFT and preference optimization plateau on statistically meaningful held-out benchmarks.

---

## 5. Model Registry & Rollback

- `model_registry` tracks `role`, `base_model`, `adapter_path`, `dataset_version`, `eval_run_id`, `status` (`candidate`|`active`|`retired`|`rolled_back`), and `promoted_by`.
- Promotion requires beating (or matching with lower retry/cost) the current active model on **every** safety metric (zero suppression, zero secret leaks) plus held-out verification pass rate.
- **Fallback always preserved:** The unmodified base model remains configured in `AIRouter` as an instant one-setting rollback target if production metrics regress.
