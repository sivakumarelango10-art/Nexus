# Configuration

NEXUS reads its settings from the root `.env`, with process environment variables taking
precedence. Start from `.env.example`. Secrets (API keys, SMTP password, Telegram bot token,
GitHub token) belong in **Windows Credential Manager**, never in `.env`:

```powershell
uv run nexus keys set GEMINI_API_KEY_01
```
```powershell
uv run nexus keys list
```

The defaults below are the values the code uses when a setting is empty or missing (`config.py`,
`ai/router.py`, `core/policy/autonomy.py`, `memory/embeddings.py`). `.env.example` may set some
of them explicitly to the same values. Check the effective result with `uv run nexus status` and
`uv run nexus doctor`. Restart the API after a change.

## GitHub

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_GITHUB_OWNER` | `sivakumarelango10-art` | Account whose repositories are managed |
| `GITHUB_AUTH_MODE` | `auto` | `auto`, `gh_cli` (your `gh auth login`), `anonymous` (public data only), `github_app` |
| `NEXUS_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN` | — | Token from the environment, if not using `gh`. Never put it in `.env`. |
| `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID`, `GITHUB_APP_PRIVATE_KEY_PATH` | — | For `github_app` mode |
| `NEXUS_GITHUB_API_URL` | `https://api.github.com` | |
| `NEXUS_HTTP_TIMEOUT_S` | `20` | |
| `NEXUS_RATE_LIMIT_RESERVE` | `10` | API calls always left unused below the rate limit |
| `NEXUS_MAX_REPO_SIZE_MB` | `500` | Larger repositories are not cloned |

## Safety and autonomy ([APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md))

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_WRITE_ALLOWLIST` | empty | `owner/repo` list NEXUS may write to, besides the fixture. Empty keeps your repositories read-only. |
| `NEXUS_FIXTURE_REPO` | `nexus-sandbox-fixture` | The authorised test target |
| `NEXUS_AUTONOMY_MODE` | `5` | Global ceiling (0 off … 5 full); a repository never exceeds it |
| `NEXUS_AUTONOMY_DEFAULT_MODE` | `2` | Mode for repositories without their own policy |
| `NEXUS_AUTO_MERGE` | `true` | Merge NEXUS PRs whose checks passed, within the write scope only |
| `NEXUS_MAX_PRS_PER_DAY` | `3` | |
| `NEXUS_MAX_NEW_REPOS_PER_WEEK` | `1` | |
| `NEXUS_NEW_REPO_VISIBILITY` | `private` | `private` or `public`. Public needs explicit owner approval. |
| `NEXUS_AUTO_CREATE_PROJECTS` | `true` | The weekly step *requests* a project; creating it still needs approval |
| `NEXUS_MIN_IDEA_SCORE` | `3.0` | |
| `NEXUS_API_TOKEN` | — | Required for every state-changing API call; without it they are disabled (503) |
| `NEXUS_DASHBOARD_PROXY_TOKEN` | — | Optional separate secret shared only by the FastAPI backend and Next.js server to cryptographically verify `dashboard_proxy` attribution on `POST /api/control/resume` (`source_verified=true`). Never expose to browser JavaScript or reuse `NEXUS_API_TOKEN`. |

## AI ([AI_PROVIDER_ROUTING](AI_PROVIDER_ROUTING.md))

| Setting | Default | Notes |
|---|---|---|
| `GEMINI_API_KEY_01…10`, `GROQ_API_KEY_01…05` | — | Credential Manager. All optional. |
| `SARVAM_API_KEY` | — | Credential Manager. Optional, for voice ([VOICE](VOICE.md)). |
| `NEXUS_VOICE_MODEL`, `NEXUS_VOICE_SPEAKER` | `bulbul:v4-flash`, `simran_en_customer` | The speaker must belong to the model. |
| `TAVILY_API_KEY` | — | Credential Manager. Optional, for general web search ([RESEARCH](RESEARCH.md)). |
| `NEXUS_RESEARCH` | `true` | `false` switches web research in chat off. It never runs unless you ask for it. |
| `NEXUS_RESEARCH_DAILY_SEARCHES` | `30` | General web searches per day (UTC). Package and advisory lookups are not counted. |
| `GEMINI_QUOTA_GROUP_nn`, `GROQ_QUOTA_GROUP_nn` | — | Quota owner of a slot; slots with the same group share one budget |
| `NEXUS_AI_QUOTA_SCOPE` | `provider` | A 429 pauses the whole provider. `group` only for verified separate entitlements. |
| `NEXUS_CLOUD_AI_ALLOWED_REPOS` | empty | Repositories (`owner/name`, letter case ignored) whose code may go to cloud models; all others stay on Ollama |
| `GEMINI_MODEL_FAST` / `GEMINI_MODEL_DEEP` | `gemini-2.5-flash` / `gemini-2.5-pro` | |
| `GROQ_MODEL_FAST` / `GROQ_MODEL_DEEP` | `llama-3.1-8b-instant` / `llama-3.3-70b-versatile` | |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | |
| `OLLAMA_MODEL` | `qwen3:4b` | |
| `NEXUS_OLLAMA_MAX_PARALLEL` | `1` | Local requests at once per Ollama server |
| `NEXUS_OLLAMA_NUM_CTX` | `8192` | Clamped to 2048–32768 |
| `NEXUS_AI_BREAKER_THRESHOLD` | `3` | Consecutive failures that open a provider group's breaker |
| `NEXUS_AI_BREAKER_COOLDOWN_S` | `120` | First breaker cooldown; doubles on re-open, capped at 900 s |

## Agents and memory ([AGENT_SYSTEM](AGENT_SYSTEM.md), [MEMORY_SYSTEM](MEMORY_SYSTEM.md))

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_AGENT_CONCURRENCY` | `3` | Agent tasks at once (heavy roles: one each) |
| `NEXUS_MEMORY_EMBEDDINGS` | `ollama` | `off` = word matching only |
| `NEXUS_MEMORY_EMBED_MODEL` | `nomic-embed-text` | |

## Sandbox ([DOCKER_SANDBOX](DOCKER_SANDBOX.md))

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_SANDBOX_CPUS` | `2` | Per step container |
| `NEXUS_SANDBOX_MEMORY` | `4g` | Memory and swap limit per step |
| `NEXUS_SANDBOX_TIMEOUT_S` | `900` | Per step |
| `NEXUS_DOCKER_AUTOSTART` | `true` | A cycle starts Docker Desktop if it is stopped |
| `NEXUS_DOCKER_START_WAIT_S` | `240` | |
| `NEXUS_DEP_CACHE` | `true` | Shared npm/pnpm/pip cache volumes for install steps |
| `NEXUS_DEP_CACHE_MAX_MB` | `10240` | Total cap, split evenly per ecosystem. Checked after every cycle; an ecosystem over its share is wiped. |

## Scheduler ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md))

| Setting | Default |
|---|---|
| `NEXUS_CYCLE_TIME` | `00:10` in IST (UTC+05:30, whatever the PC's time zone); `12:10 AM` also accepted |
| `NEXUS_CYCLE_GRACE_HOURS` | `1` |
| `NEXUS_CYCLE_STALE_MINUTES` | `20` |
| `NEXUS_CYCLE_CATCHUP_HOURS` | `23` |
| `NEXUS_CYCLE_AUTO_RECOVER` | `true` (see [SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md#catching-up)) |
| `NEXUS_CYCLE_RECOVERY_ATTEMPTS` | `3` |
| `NEXUS_CYCLE_RETRY_MINUTES` | `30` (minimum 5) |
| `NEXUS_CYCLE_RECOVER_MIN_BATTERY` | `50` (`101` = mains power only) |
| `NEXUS_CYCLE_RECOVER_NEEDS_INTERNET` | `true` |
| `NEXUS_DAILY_CHECK` | `true` (daily contribution check, [SCHEDULER_OPERATIONS §8](SCHEDULER_OPERATIONS.md#8-daily-contribution-check)) |
| `NEXUS_MONITOR_HOURS` | `6` (scan an allowed repository again after this long, [§9](SCHEDULER_OPERATIONS.md#9-monitoring-between-the-checks); `0` = off) |
| `NEXUS_MONITOR_DAILY_SCANS` | `12` |
| `NEXUS_SNAPSHOT_PUBLISH` | `false` (public status page on Cloudflare Pages, [DEPLOYMENT §3](DEPLOYMENT.md)) |
| `NEXUS_SNAPSHOT_PROJECT` | empty (the Pages project name) |
| `NEXUS_SNAPSHOT_DETAIL` | `summary` (private repositories as counts only) or `full` |
| `NEXUS_SNAPSHOT_EVERY_MINUTES` | `60` (minimum 15) |
| `NEXUS_DAILY_SCAN_LIMIT` | `5` |
| `NEXUS_BACKUP_KEEP` | `14` |
| `TZ` | your time zone (`Asia/Kolkata` in `.env.example`) |

## Notifications ([NOTIFICATIONS](NOTIFICATIONS.md))

| Setting | Default |
|---|---|
| `NEXUS_NOTIFY_DESKTOP` / `NEXUS_NOTIFY_DESKTOP_MIN` | `false` / `WARNING` |
| `NEXUS_NOTIFY_EMAIL_TO`, `NEXUS_NOTIFY_EMAIL_FROM`, `NEXUS_SMTP_HOST`, `NEXUS_SMTP_USER` | — |
| `NEXUS_SMTP_PORT` | `587` |
| `NEXUS_NOTIFY_EMAIL_MIN` | `ERROR` |
| `NEXUS_TELEGRAM_CHAT_ID` / `NEXUS_NOTIFY_TELEGRAM_MIN` | — / `ERROR` |
| `NEXUS_NOTIFY_MUTE` | empty |
| `NEXUS_NOTIFY_DEDUPE_MINUTES` | `360` |
| `NEXUS_NOTIFY_RETENTION_DAYS` | `90` |
| `NEXUS_SMTP_PASSWORD`, `NEXUS_TELEGRAM_BOT_TOKEN` | Credential Manager only |

## Updates and self-repair ([SELF_CARE](SELF_CARE.md))

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_SELF_UPDATE` | `notify` | `off`, `notify` or `install` (nightly, tested first, rolled back on failure) |
| `NEXUS_SELF_REPAIR` | `notify` | `off`, `notify` or `prepare` (one fix a night; you approve every push) |
| `NEXUS_SELF_REPO` | `Nexus` | The repository NEXUS comes from |

## API, dashboard and storage

| Setting | Default | Notes |
|---|---|---|
| `NEXUS_API_HOST` / `NEXUS_API_PORT` | `127.0.0.1` / `8765` | Keep the API on loopback ([DEPLOYMENT](DEPLOYMENT.md)) |
| `NEXUS_API_URL` | `http://127.0.0.1:8765` | Read by the dashboard server. `start_nexus.ps1` sets it when `NEXUS_API_PORT` is not 8765 |
| `NEXUS_DASHBOARD_HOSTS` | empty | Extra host names the dashboard accepts (DNS-rebinding guard) |
| `NEXUS_DATA_DIR` | `./data` | Database, backups, logs, reports |
| `NEXUS_DATABASE_URL` | `sqlite:///<data>/database/nexus.db` | SQLite only for backups |
