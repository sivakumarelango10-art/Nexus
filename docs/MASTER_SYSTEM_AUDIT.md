# NEXUS AI — Master System Audit

_Audit date: 2026-12-06. Method: direct inspection of the checkout, the live SQLite database, running
processes, Windows scheduled tasks, Docker, Ollama and the test suites. Every number below was read
from the system on this date; nothing is estimated. Where something was **not** verified it says so._

## 1. Working-tree and agent state

| Item | Finding |
|---|---|
| Branch | `main`, clean at `13e372b` when the audit started, in sync with `origin/main` |
| CI | green for `13e372b`, `f424422`, `b99a26b` |
| Other coding agents | Antigravity (`agy`) had committed `b99a26b` earlier; it was **not running** during this audit. No foreign uncommitted changes were present, so nothing had to be preserved or merged |
| Active scans at start | one worker (all 39 repositories) was still running job #39 (AgentSINC). It was **not** interrupted; the rescan in §5 started only after it exited on its own (39/39 succeeded) |

## 2. Runtime environment

| Component | State |
|---|---|
| Python | 3.13 via `uv`; package `backend/nexus` |
| API | FastAPI on `127.0.0.1:8765` (listening) |
| Dashboard | Next.js 16 on `:3000` (listening) |
| Docker | 29.9.3, used for every scan/test/install of repository code |
| Ollama | `qwen3:4b`, `syllora-qwen`, `nomic-embed-text` |
| GitHub auth | `gh` CLI credential, login `sivakumarelango10-art`; client read-only, writer policy-gated |
| Scheduled tasks | "NEXUS AI daily cycle" 02:00, `--scheduled`, WakeToRun=True, state Ready, **has not run yet** (last result 267011 = never run). "NEXUS AI health check" at logon: last run OK |
| Startup | `NEXUS AI.lnk` → `start_nexus.ps1 -NoBrowser` (mutex: no duplicate instances) |
| Wake timers | enabled on AC (RTCWAKE=1) |
| Database | `data/database/nexus.db`, WAL, 14 tables, ~2 000 rows, audit chain verified (177 entries) |
| Disk | `workspace/` scan clones 441 MB; `data/logs` 38 KB |

## 3. Configuration review (values never printed)

| Setting | Value / count | Assessment |
|---|---|---|
| `NEXUS_WRITE_ALLOWLIST` | empty | only the private fixture repo is writable — correct |
| `NEXUS_AUTO_MERGE` | true | merges only through the risk gate on writable repos (= fixture) |
| `NEXUS_MAX_PRS_PER_DAY` / `NEXUS_MAX_NEW_REPOS_PER_WEEK` | 3 / 1 | conservative |
| `NEXUS_CYCLE_AUTO_RECOVER` | false | kept false as required |
| Gemini key slots | 10 configured, **10 distinct quota groups** | see finding A-1 |
| Groq key slots | 5 configured, **5 distinct quota groups** | see finding A-1 |
| Notification secrets | email/Telegram not configured | not live-tested (finding A-6) |

## 4. Findings

| ID | Severity | Finding | Status |
|---|---|---|---|
| A-1 | **High (policy)** | On HTTP 429 the AI router cooled down only the quota *group* and then tried the provider's next declared group. With 15 distinct groups declared, that is rotating projects/accounts to get around rate limits, which the master spec forbids and which `docs/AI_PROVIDER_STRATEGY.md` already claimed was not happening | **Fixed**: `NEXUS_AI_QUOTA_SCOPE=provider` (default) pauses the whole provider; `group` is an explicit, documented opt-in. Tests added |
| A-2 | **High (correctness)** | Partial scans kept their full health score: e.g. SHADOW-HUNT showed health 88 at 14 % coverage, SINC-CRM 92 at 38 %, Typing-Agent 98 at 75 %. A dashboard reader would take these as healthy | **Fixed**: explicit coverage model (`intelligence/coverage.py`); partial scans are capped at their coverage and unscored below 50 %; the 5 affected stored scans were reassessed (raw score kept in `summary.raw_health`, audit-logged) |
| A-3 | High | pnpm/yarn installs exited in ~1 s (corepack ENOENT) and empty repositories were reported as failed | Fixed in `13e372b` (verified: pnpm installs now run, empty repos → `empty`) |
| A-4 | Medium | After A-3, pnpm installs still failed on this host: the network delivers ~220 KB/s and pnpm's 60 s fetch timeout aborts large tarballs (`next`, `typescript`, swc). The finding text was 300 chars of progress lines, hiding the real error | **Fixed**: 600 s fetch timeout + retries for npm/pnpm; noise filtered from evidence; network failures recorded as `dependency-install-network` (environment/info), not as a code defect |
| A-5 | Medium | Secret scanner marked every pattern hit `confirmed`, including test fixtures, docs, CI service URLs and `.env.example`. 27 open "confirmed" secret findings; both `private-key` criticals (Nexus `tests/unit/test_redaction.py`, AgentHQ audit doc) were header strings with no key material | **Fixed**: path context + key-material check + local-host check set confidence with recorded evidence; no match is hidden. Human triage (`false_positive` / `accepted_risk`, reason required, audit-logged, carried to later scans, excluded from health) via CLI and token-protected API |
| A-6 | Medium | Email and Telegram channels have never delivered (no credentials configured). Desktop toast is live-verified | Open — needs the owner to store credentials (`nexus keys set …`); not claimed as working |
| A-7 | Medium | The 02:00 scheduled cycle has never fired since registration; no real overnight/reboot run has been observed | Open — first evidence expected 2026-12-07 02:00 |
| A-8 | Medium | Worker lease was 1 h with no heartbeat: a scan longer than that could be claimed by a second worker; scans cut off by a closed worker stayed `running` forever | **Fixed**: lease heartbeat every lease/4 while a handler runs; interrupted scans are marked failed at worker start (never counted as results) |
| A-9 | Low | No restore test existed for backups | **Fixed**: `nexus backup --verify-restore` (scratch copy, integrity, audit chain, row-count comparison); real drill passed on `nexus-20261206-142013.db` |
| A-10 | Low | Shell-redirected logs (`scheduler.log`, `scan-all.log`, `rescan.log`) are not rotated; only `nexus.jsonl` uses a rotating handler | **Fixed**: size-based rotation (10 MB × 5) at the start of every daily cycle; open files are skipped and retried |
| A-11 | Info | Spec stages not implemented: multi-agent orchestration, long-term memory, autonomy modes 1–5 with per-repo policies, several handover documents. (Dashboard triage and cancelling a running scan were built during this audit.) | Tracked in `IMPLEMENTATION_TRACKER.md` |

## 5. Repository fleet (43 accessible repositories)

State after the targeted rescan (see `IMPLEMENTATION_TRACKER.md` §Rescan for the per-repository table):

- Complete scans (`succeeded`) with high confidence: the majority of the fleet; health is the real
  score from all applicable checks.
- Partial scans are now labelled partial with their coverage and confidence; none shows 100.
- Empty repositories (`elanxzzagent`, `github-account-picker-test`) are `empty`, not failed.
- Dependency installs on this host are network-bound; repositories whose install cannot finish are
  partial with a `dependency-install-network` environment note, not a code finding.

## 6. Safety invariants re-checked

- GitHub client remains read-only; all writes go through `GitHubWriter` + `WritePolicy` (allowlist empty → fixture only).
- Repository code runs only in Docker (non-root, cap-drop ALL, read-only root, no-new-privileges, network only for installs).
- No tokens printed or logged during this audit; secrets in findings are reported by location only.
- No scan clone, credential or temporary file is committed (`workspace/`, `data/`, `.env` are git-ignored).
- Nothing in the owner's existing repositories was modified.
