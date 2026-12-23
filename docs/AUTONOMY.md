# Autonomy modes, repository policies and approvals

This document describes what NEXUS may do on its own, how you change that, and how approvals
work. The code lives in `backend/nexus/core/policy/autonomy.py`, a protected path, plus
`backend/nexus/autonomy/` (approvals and kill switch). Tests are in
`tests/unit/test_autonomy.py` and `apps/dashboard/e2e/gates.spec.ts` (search "autonomy").

## 1. The five modes

| Mode | Name | What NEXUS does on its own |
|---|---|---|
| 1 | observe | Scans and reports. Nothing else. |
| 2 | analyze | Also uses AI for diagnosis and recommendations. Nothing is changed. |
| 3 | assist | Also prepares patches, verifies them in the sandbox and pushes them to `nexus/*` branches where branch pushes are allowed. Every pull request and every merge waits for your approval. |
| 4 | controlled | The same as mode 3 on a real repository. In the private fixture it also opens pull requests on its own, for approved finding categories within the change limits. |
| 5 | full | Runs the whole pipeline, merging through the merge gate only where the hard rules allow it (today: the private fixture). |

Each mode maps every operation to `allow`, `approval` (ask a person first) or `deny`:

| Operation | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| `scan` | allow | allow | allow | allow | allow |
| `ai_analysis` | deny | allow | allow | allow | allow |
| `propose_patch` | deny | deny | allow | allow | allow |
| `branch_push` | deny | deny | allow** | allow** | allow** |
| `open_pr` | deny | deny | approval | approval (fixture: allow*) | approval (fixture: allow*) |
| `merge` | deny | deny | approval | approval | approval (fixture: allow*) |
| `create_repo` | deny | deny | approval | approval | approval |

\* Automatic only when the repository policy's conditions hold (section 3). Otherwise the action
becomes an approval request.

\*\* Only to `nexus/*` branches of repositories allowed by `NEXUS_BRANCH_PUSH_ENABLED`, its scope and
its allowlist. A change above the automatic risk, file or line limit asks first. A branch alone is
not a contribution on GitHub.

## 2. How the effective permission is decided

For each repository and operation NEXUS takes the **strictest** of the following:

1. **The mode's default**, using the effective mode:
   `min(global limit, repository mode or default mode)`.
2. **Global operation overrides.** For example, "merge: always ask me".
3. **Repository operation overrides.** These can only tighten; `allow` means "as the mode allows".
4. **Hard rules**, which no setting can loosen:
   - The emergency stop denies every operation except read-only scanning. Chat answers are not an
     operation and continue; they follow `ai_analysis` with STOP left out ([AGENT_CHAT §4](AGENT_CHAT.md)).
   - `open_pr` and `merge` are `deny` for every repository except the private fixture and those in `NEXUS_WRITE_ALLOWLIST`. `branch_push` has its own switch and allowlist.
   - A pull request on a real repository is never opened without a person's approval, so `open_pr` is at most `approval` for anything except the fixture. `NEXUS_AUTO_OPEN_PR=false` asks there too.
   - A real repository is never merged without a person's approval, so `merge` is at most `approval` for anything except the fixture.
   - A new repository is never created without a person's approval, except the fixture.
   - Archived, disabled or inaccessible repositories are never written to.
   - `NEXUS_AUTO_MERGE=false` turns every automatic merge into an approval.
   - Risk tier `critical` is never published or merged. Tier `high` always needs a person.

Defaults:
- **Global limit:** `NEXUS_AUTONOMY_MODE`, default 5.
- **Default for repositories without a policy:** `NEXUS_AUTONOMY_DEFAULT_MODE`, default 2.
- **The fixture**, when it has no policy of its own, is mode 5.

Once you change these from the dashboard or CLI, the values are stored in the database
(`system_state`) and take precedence over the environment.

With these defaults NEXUS behaves exactly as before:
- Your real repositories are scanned and analysed, never changed.
- The fixture is repaired and merged autonomously.
- One deliberate difference: the weekly project creator now asks before creating a repository.

## 3. Repository policies

A policy can set any of the following. Anything left unset is inherited.

| Setting | Values | Default |
|---|---|---|
| mode | 1–5 | the default mode |
| operation overrides | `deny` / `approval` per operation | none |
| categories repaired without asking (modes 4–5) | `build type lint security test dependency secret environment` | `lint type test build` |
| automatic risk limit | `low` or `medium` | `low` |
| max files / max lines per automatic change | up to 10 / 300 | 3 / 60 |
| pull requests per day for this repository | up to 10 | 1 |
| rollback on failure | `delete_branch` or `keep_branch` | `delete_branch` |

A verified patch becomes a pull request **without asking** only when all of these hold:
- `open_pr` is `allow`, which is possible only for the private fixture.
- The finding's category is approved for automatic repair.
- The risk tier is at or below the automatic limit.
- The change is within the size limits.
- The repository's daily PR limit is not reached.

If any of these fails, NEXUS asks for approval and records the reasons in the approval.

The global `NEXUS_MAX_PRS_PER_DAY` cap always applies on top.

## 4. Approvals

An approval records exactly what you are approving through its **pin**:

| Kind | What it allows | Pinned to |
|---|---|---|
| `branch_push` | push a verified patch to its own `nexus/` branch | the patch's diff hash |
| `open_pr` | publish a verified patch as a branch and pull request | the patch's diff hash |
| `merge` | merge a NEXUS pull request through the merge gate | the pull request's head SHA |
| `create_repo` | create a private repository from a project idea | the repository name |

**Lifecycle:** `pending` becomes `approved`, `rejected` or `expired` (after 7 days). An `approved` approval then becomes `executed` or `failed`.

A request nobody answers in 7 days counts as `expired` from that moment: it leaves "Waiting for
you" and the counts, and NEXUS does nothing. An expired request for a new repository has an
**Ask me again** button (under **All**), which opens a new request for the same idea. Other kinds
are pinned to a change, so NEXUS prepares and asks again itself.

**Deciding** records a reason in the audit log. On the dashboard the note is optional; without one
the log says so. The CLI and the API need a reason of at least 5 characters.

**During an emergency stop** you can reject but not approve: an approved action could not be
queued, so it would never run. The request keeps waiting.

**When you approve:**
- The action is queued as an `approval` job.
- The dashboard starts a worker if none is running.
- From the CLI, it runs with the next `nexus worker` or daily cycle.
- At execution every policy is checked again (stop, mode, write scope).
- The GitHub writer itself refuses the request unless an approved, unexpired approval with the **same pin** exists. A different change, even to the same finding, needs a new approval.
- An approval is used once.

**When you reject:**
- A proposed patch returns to a local proposal and its finding reopens.
- NEXUS does not ask about that finding again for 30 days.
- A rejected merge leaves the pull request open for people.

**No duplicates:**
- Asking again for an identical change returns the existing approval.
- A finding with a change already pending, proposed, blocked or failed twice on the same commit is skipped by the planner.

**Notifications:** each new request raises an `approval_required` notification.

### When something goes wrong

Each failure leaves an honest, safe state. Each row is tested in `tests/unit/test_approval_failures.py` against the real repair, publish and merge code, with an in-memory GitHub.

| Situation | What NEXUS does | State afterwards |
|---|---|---|
| The patch does not fix the finding (verification fails) | Retries once with the tester's feedback, then gives up. Nothing is offered for approval. | Job `failed`, finding `open`, no GitHub request |
| The patch introduces a new finding (for example a committed credential) | Same as above; the new finding is named in the reason | Job `failed`, finding `open`, nothing written |
| The diff changed after approval (a later attempt produced another patch) | The approval is pinned to the old diff hash, so the writer refuses | Job `failed`, nothing written; the new diff needs its own approval |
| The stored patch no longer matches the approved diff (edited contents or diff text) | Before any write, the diff is rebuilt from the base commit's files and the stored contents, then compared with the approved diff and its hash | Job `failed`, nothing written |
| The PR head changed after the merge approval (someone pushed) | The merge gate and GitHub's own `sha` check refuse; a comment on the PR says why | PR left open, default branch untouched |
| CI fails | No merge; a comment on the PR lists the reasons | PR open; it merges once CI passes on the same head |
| The approval expired before it was carried out | The writer finds no valid approval; `expire_stale` marks it `expired` | Nothing written; the patch goes back to a local proposal |
| The default branch moved after approval | Refused as a stale base | Job `failed`, finding `open`, nothing written |
| Duplicate request, decision or execution | The identical request is reused; deciding twice is refused; an executed approval is skipped | Exactly one PR |
| The worker stopped mid-publish | The approval stays `approved`; the next run deletes the half-made `nexus/` branch of that job (never adopting unknown content) and starts over; audited as `repair.resumed` | One branch, one PR |
| A repair was interrupted while generating or verifying | At worker start, jobs untouched for 6 hours are marked failed and their findings reopen (`repair.interrupted`). Jobs of a repository with a repair goal still running are left to the agents, which resume from checkpoints. | Finding `open` |
| A failure after the commit (for example the PR request fails) | The `nexus/` branch is deleted (unless the repository's rollback is `keep_branch`) | Job `rolled_back`, finding `open`; if the deletion itself fails, the job is `failed` and the branch is reported, not hidden |
| GitHub rate limit (primary or secondary) | Nothing is used up: the job and approval keep their state and the approved action runs again in the next cycle; no retry loop | Job unchanged, approval `approved`, `repair.rate_limited` in the audit log |

Known limit: if the worker stops in the instant between GitHub opening the pull request and NEXUS recording it, the next run deletes that branch, which closes the orphan pull request on GitHub, and opens a new one. There are never two open pull requests for one job, but the closed one stays in the repository's history.

## 5. Emergency stop and kill switch

- **Emergency stop** (`nexus stop`, or the top-bar button) writes `data/STOP`:
  - Every side effect is denied.
  - The worker exits before its next job.
  - `nexus resume --reason "…" --confirm` clears it.
- **Kill switch** (`nexus autonomy kill --reason …`, or the Autonomy page):
  - Engages the stop.
  - Drops the global limit to mode 1.
  - Cancels every queued job.
  - Asks running jobs to stop at their next safe point.
  - Records the previous mode.
  - Resuming clears only the stop: you raise the limit again yourself, on purpose.

## 6. Using it

Dashboard: **Autonomy & approvals**. It has:
- the global limit, default mode and overrides;
- the kill switch;
- the approval queue, showing each patch's diff;
- the per-repository policy editor;
- the mode matrix;
- the autonomy history.

The nav badge counts pending approvals.

```powershell
uv run nexus autonomy modes
```
```powershell
uv run nexus autonomy show
```
```powershell
uv run nexus autonomy show qraftly
```
```powershell
uv run nexus autonomy set-global --mode 4 --default-mode 2 --reason "allow controlled repairs"
```
```powershell
uv run nexus autonomy set qraftly --mode 3 --op merge=deny --categories lint,type --reason "trial"
```
```powershell
uv run nexus autonomy reset qraftly --reason "trial over"
```
```powershell
uv run nexus approvals
```
```powershell
uv run nexus approvals show 12
```
```powershell
uv run nexus approvals approve 12 --reason "diff reviewed"
```
```powershell
uv run nexus approvals reject 12 --reason "fix it differently"
```
```powershell
uv run nexus autonomy kill --reason "something looks wrong"
```

API (every change needs `X-Nexus-Token` and a reason; the dashboard proxies through
`/control/autonomy`, same-origin only):

| Method and path | Purpose |
|---|---|
| `GET /api/autonomy` | global settings, modes, every repository's effective policy |
| `GET /api/autonomy/repositories/{owner}/{name}` | one effective policy with reasons |
| `POST /api/autonomy/global` | change the limit, the default mode or overrides |
| `POST /api/autonomy/repositories/{owner}/{name}` | change a policy; fields left out are unchanged, `null` resets one |
| `POST /api/autonomy/repositories/{owner}/{name}/reset` | remove a policy |
| `POST /api/autonomy/kill` | kill switch |
| `GET /api/approvals?status=pending` | approvals, with the diff for patch approvals |
| `POST /api/approvals/{id}/decide` | `{"decision": "approve" \| "reject", "reason": "…"}` |
| `GET /api/autonomy/history` | audit entries for autonomy changes, approvals and stops |

## 7. Enabling writes to a real repository

Two separate steps, both deliberate:

1. Add the repository to `NEXUS_WRITE_ALLOWLIST` in `.env`. This is authorisation, which only
   the owner of the machine can give; it cannot be changed from the dashboard.
2. Give it a mode of 3 or higher. Start with 3 (assist): every pull request and merge waits for
   you. That stays so in modes 4 and 5.

Merges into a real repository always wait for your approval, whatever the mode.

## 8. Audit

Every change to modes, policies or overrides is appended to the hash-chained audit log, as is
every approval request and decision, every execution and the kill switch. Each entry carries the
actor, what changed, and your reason. Run `uv run nexus audit-verify` to check the chain.
