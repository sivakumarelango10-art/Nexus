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
| 3 | assist | Also prepares patches and verifies them in the sandbox. Every pull request and every merge waits for your approval. |
| 4 | controlled | Also opens pull requests on its own, but only for approved finding categories within the change limits. Merges wait for your approval. |
| 5 | full | Runs the whole pipeline, merging through the merge gate only where the hard rules allow it (today: the private fixture). |

Each mode maps every operation to `allow`, `approval` (ask a person first) or `deny`:

| Operation | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| `scan` | allow | allow | allow | allow | allow |
| `ai_analysis` | deny | allow | allow | allow | allow |
| `propose_patch` | deny | deny | allow | allow | allow |
| `open_pr` | deny | deny | approval | allow* | allow* |
| `merge` | deny | deny | approval | approval | allow* |
| `create_repo` | deny | deny | approval | approval | approval |

\* Automatic only when the repository policy's conditions hold (section 3). Otherwise the action
becomes an approval request.

## 2. How the effective permission is decided

For each repository and operation NEXUS takes the **strictest** of the following:

1. **The mode's default**, using the effective mode:
   `min(global limit, repository mode or default mode)`.
2. **Global operation overrides.** For example, "merge: always ask me".
3. **Repository operation overrides.** These can only tighten; `allow` means "as the mode allows".
4. **Hard rules**, which no setting can loosen:
   - The emergency stop denies every operation except read-only scanning.
   - Only the private fixture and repositories in `NEXUS_WRITE_ALLOWLIST` are ever written to. For any other repository, `open_pr` and `merge` are `deny`.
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
- `open_pr` is `allow`.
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
| `open_pr` | publish a verified patch as a branch and pull request | the patch's diff hash |
| `merge` | merge a NEXUS pull request through the merge gate | the pull request's head SHA |
| `create_repo` | create a private repository from a project idea | the repository name |

**Lifecycle:** `pending` becomes `approved`, `rejected` or `expired` (after 7 days). An `approved` approval then becomes `executed` or `failed`.

**Deciding** needs a reason of at least 5 characters, which is kept in the audit log.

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

## 5. Emergency stop and kill switch

- **Emergency stop** (`nexus stop`, or the top-bar button) writes `data/STOP`:
  - Every side effect is denied.
  - The worker exits before its next job.
  - `nexus resume` clears it.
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
   you. Mode 4 lets NEXUS open pull requests on its own for the approved categories.

Merges into a real repository always wait for your approval, whatever the mode.

## 8. Audit

Every change to modes, policies or overrides is appended to the hash-chained audit log, as is
every approval request and decision, every execution and the kill switch. Each entry carries the
actor, what changed, and your reason. Run `uv run nexus audit-verify` to check the chain.
