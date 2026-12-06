# NEXUS AI — GitHub Integration

## 1. Authentication stages

**Stage 1 (now): borrowed CLI credential.** `nexus` resolves a token in this order:
1. `NEXUS_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN` environment variable (for CI only),
2. `gh auth token` (the GitHub CLI's own secure store),
3. anonymous — public repositories only, 60 requests/hour.

`GITHUB_AUTH_MODE=gh_cli` makes (2) mandatory; `anonymous` forces (3). The token lives only in
process memory.

**Stage 2 (Phase 9): dedicated GitHub App "NEXUS AI".** Installed on the owner account for all
repositories (including future ones). Permissions: Metadata R, Contents RW, Pull requests RW, Issues RW,
Actions R, Checks R, Workflows R, Administration none. The app's private key sits in Windows
Credential Manager; the worker mints 1-hour installation tokens on demand.

## 2. Discovery semantics

| Mode | Endpoint | Sees |
|---|---|---|
| Authenticated | `GET /user/repos?affiliation=owner,collaborator,organization_member` | public + private repos the token can access, with `permissions` |
| Anonymous | `GET /users/{owner}/repos?type=owner` | public repos owned by `owner`; permissions unknown |

Pagination follows the `Link: rel="next"` header (100 per page, hard cap 50 pages).

**Missing / revoked detection** only marks repositories missing *within the scope that was observed*:
an anonymous run never marks a private repository missing just because it couldn't see it.

## 3. Enrichment (per repository, 6 GET calls + up to 4 manifest reads)

| Data | Call |
|---|---|
| Languages (bytes) | `GET /repos/:o/:r/languages` |
| Last commit + branch protection | `GET /repos/:o/:r/branches/:default` (`commit`, `protected`) |
| Branch count | `GET /repos/:o/:r/branches?per_page=1` → `Link rel="last"` page number |
| Open PR count | `GET /repos/:o/:r/pulls?state=open&per_page=1` → same technique |
| Workflow count | `GET /repos/:o/:r/actions/workflows?per_page=1` → `total_count` |
| File tree (stack markers) | `GET /repos/:o/:r/git/trees/:branch?recursive=1` |
| Dependency manifests (≤ 4, ≤ 200 KB, depth ≤ 2, vendored dirs skipped) | `GET /repos/:o/:r/contents/:path?ref=:branch` |

Empty repositories (404/409) are handled and recorded, not treated as failures.

**Rate budget.** The client records `X-RateLimit-Remaining` on every response. Enrichment stops when
remaining ≤ reserve (default 10) and leaves the rest `pending`; the next run continues with the
stalest repositories first. Authenticated: 5,000/h ≫ 42 repos × ≤10 calls (measured: 306 calls for
a full pass). Anonymous: ~5 repos per hour.

## 4. Error handling

- 5xx / network errors: 3 attempts with exponential backoff.
- 403/429 with `X-RateLimit-Remaining: 0`: `RateLimitExhausted` (run ends cleanly, partial results kept).
- Secondary rate limit with `Retry-After` ≤ 60 s: wait and retry once; otherwise stop.
- Login mismatch: abort before any write to the database.

## 5. Read-only guarantee (Phase 1)

`GitHubClient.request` refuses every method except GET/HEAD. Write operations arrive in Phase 5 as a
separate `GitHubWriter` that requires a policy decision object for every call.

## 6. Commands

```powershell
uv run nexus status            # auth mode, login, rate limit
uv run nexus discover          # run discovery + enrichment
uv run nexus inventory         # table of repositories
uv run nexus serve             # API on http://127.0.0.1:8765
```
