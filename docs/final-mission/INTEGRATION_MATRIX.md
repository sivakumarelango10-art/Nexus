# Integration matrix

Dashboard: **Integrations** (`/integrations`; the old `/providers` redirects there).
API: `GET /api/integrations` (status, no probes) and `POST /api/integrations/{github|ai|platform}/test`
(token-protected through the dashboard's server route, audited as `integration.test`).

Rules applied everywhere:

- No endpoint returns a secret value. Secrets are reported only as configured / not configured
  (and by name in configuration problems). Tests check this (`test_integrations_api.py`).
- "Verified" needs a real test that passed. Configuration alone shows as "configured".
- Secrets are entered only in the terminal (`nexus keys set`, `nexus notify setup`), through
  hidden prompts into the Windows Credential Manager. The dashboard has **no** secret-entry
  form. This is a deliberate decision: a browser form would widen the attack surface of the
  local API and add a path where a secret passes through page JavaScript.
- There is no arbitrary-command integration. Targets are allowlisted twice (dashboard route,
  then API).

| Integration | Status shown | Test (what it really does) | Receipt / history | Configure |
|---|---|---|---|---|
| AI providers (Ollama, Gemini 10 slots, Groq 5 slots) | Configured, healthy or unreachable, cooldown, models | Fresh provider health pass (model-list calls; no generation, no token spend) | `integration.test` target `ai` | `nexus keys set <NAME>` |
| GitHub | Auth setting, credential kind, signed-in login, rate limit, last discovery run | `GET /rate_limit` (free) + `GET /user`; read-only client | `integration.test` target `github` (no login or token stored) | `gh auth login` or `NEXUS_GITHUB_TOKEN` |
| Notifications: desktop, email, Telegram | Configured, last delivery receipt (status, attempts, time, redacted error), owner-confirmed arrival | "Send TEST notification…" asks first, then sends a real TEST message to every enabled channel | `notifications` / `notification_deliveries`; arrivals `notify.test_arrival` | `nexus notify setup` |
| Platform: database, backups, scheduler, queue, Docker, disk | Doctor checks from DB and files; a check that needs a probe (Docker) shows "not checked" until a live check runs | "Run live checks": doctor with probes (Docker engine, Ollama, Windows Task Scheduler) | `integration.test` target `platform` | `nexus doctor`, `install_task.ps1` |
| Project creator | On its own page (`/projects`) with the `create_repo` policy decision | — | approvals and audit | autonomy policy |

## Verification

| Check | Result | Evidence |
|---|---|---|
| API unit tests (status, GitHub test read-only and audited, failure not claimed, unknown target 404, no token in any response, unprobed check never shown as working) | TESTED | `tests/unit/test_integrations_api.py` (4 passed) |
| Dashboard e2e: real button → test passes → receipt in history; send-test asks first and Cancel sends nothing; same-origin, allowlist and token enforced | TESTED | `e2e/gates.spec.ts` (integrations tests), fixture API with a fake read-only GitHub transport |
| Live tests on the owner's machine | see `OPERATIONAL_EVIDENCE.md` | |
