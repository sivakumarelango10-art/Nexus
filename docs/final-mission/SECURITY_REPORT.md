# Security report: final mission

Run on 2026-12-07 at about 23:00 IST, on the working tree that holds the final-mission changes.
Every scanner ran locally from tools already cached on this machine; nothing new was downloaded.

## Scanner results

| Gate | Tool | Scope | Result |
|---|---|---|---|
| Secrets in Git history | gitleaks 8 (`gitleaks git .`) | 78 commits, 2.4 MB | **No leaks found** |
| Secrets in working tree | gitleaks 8 (`gitleaks dir .`) | 540 MB, including ignored folders | 119 raw hits. 3 are in tracked files, all false positives (below). The other 116 are in Git-ignored, never-committed paths. |
| Python dependencies | pip-audit 2.10.1 on `uv export --no-dev` | runtime lock | **No known vulnerabilities** |
| Python code | bandit (medium severity and above) | `backend/nexus` | 4 hits, all reviewed false positives (below) |
| GitHub Actions | zizmor 1.33.1 (offline) | `ci.yml`, `public-snapshot.yml` | **No findings** (4 suppressed by existing inline justifications) |
| Dashboard dependencies | `npm audit --omit=dev` | production dependencies | **0 vulnerabilities** |

### Hits reviewed

- **`.env.example` lines 31 and 33** (`GROQ_API_KEY_01`, `GROQ_API_KEY_03`): the values are
  empty. The rule matched only the key names.
- **`tests/unit/test_memory.py:114`**: a made-up `AKIA…` string. The test checks that memory
  refuses to store anything that looks like a key.
- **Ignored paths** (`.env`, `.venv`, `.next*`, `.pytest_cache`, `data/database/*.db-wal`,
  `workspace/repositories/*`): local runtime files and read-only clones of the owner's
  repositories. None of them is tracked; `git ls-files` is the source for that split. Findings
  inside the cloned repositories are reported per repository by NEXUS's own secret scan, which
  stores only a masked fingerprint.
- **bandit B108** (`execution/sandbox.py:117, 157`): `/tmp` is a size-limited `tmpfs` inside
  the read-only Docker sandbox, not a host temporary folder.
- **bandit B104** (`intelligence/secrets_scan.py:68`): `0.0.0.0` appears in a set of host names
  that the scanner matches in text. Nothing binds to it.

## Changes made in this mission and their security properties

| Area | Property | How it is enforced | Test |
|---|---|---|---|
| Integrations API | No secret value ever leaves the API; only configured / not configured | Response built from booleans and names; delivery errors pass through `nexus.redaction` | `tests/unit/test_integrations_api.py` (asserts the token and a planted secret never appear) |
| Integration tests (`POST /api/integrations/{target}/test`) | Only `github`, `ai`, `platform`; no arbitrary command | Allowlist in the dashboard route (unknown → 400) and again in the API (unknown → 404); bearer token required | e2e: "integration tests are same-origin, allowlisted and token-protected" (cross-origin 403, `shell` and `../github` 400, API without token 401) |
| Dashboard control route | Token added server-side; refuses cross-origin requests | Same-origin check before forwarding | same e2e test |
| GitHub test | Read-only: `GET /rate_limit`, `GET /user`; login and token never stored in the audit receipt | `ops/integrations.py::test_github`, `record_test` | unit tests |
| TEST notification | Two-step confirm in the UI; sends only a message titled "NEXUS TEST notification" | `integrations/page.tsx` | e2e: cancel path sends nothing, confirm path leaves a receipt |
| Secret entry | None in the browser. Owner uses `nexus keys set` (hidden prompt → Windows Credential Manager) | No form; no secret in `localStorage` | `localStorage` holds only the e2e fault-injection flag (`nexus:fault`) |
| API GET proxy | Path allowlist regex; `integrations` added | `src/app/api/[...path]/route.ts` | the /integrations e2e tests load through it |

## Unchanged controls (re-checked)

- The GitHub client has no write methods (`github/client.py`). Writes to other repositories go
  through the autonomy policy, branches and pull requests only.
- Audit chain intact: `uv run nexus audit-verify` reported 571 entries valid at the baseline.
- Docker sandbox flags unchanged: non-root uid 10001, `--cap-drop ALL`, `no-new-privileges`,
  read-only root, `--network none` unless a step needs it, memory and PID limits, never the
  Docker socket.
- `NEXUS_AI_QUOTA_SCOPE=provider` and `NEXUS_CYCLE_AUTO_RECOVER=false` unchanged.
- No security check, branch protection, approval control or audit log was disabled.

## Outstanding owner action

**Rotate the Gmail App Password.** An earlier session exposed it. Only the owner can do this:

1. Revoke the old app password in the Google account (Security → App passwords).
2. Create a new one.
3. Store it in a terminal: `uv run nexus keys set NEXUS_SMTP_PASSWORD` (the prompt is hidden;
   the value goes to the Windows Credential Manager).
4. Then run `uv run nexus notify check` and send one TEST notification from Integrations.

Until this is done, criterion 30's email channel works but uses a credential that must be
treated as compromised. This report does not claim the rotation has happened.
