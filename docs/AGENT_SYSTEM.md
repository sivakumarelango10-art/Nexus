# Multi-agent orchestration

NEXUS works through ten agents. A **manager** plans each piece of work (a *goal*) into tasks;
each task belongs to one agent role. Agents talk only through **typed messages** stored in
SQLite. The code is in `backend/nexus/agents/`, the tests in `tests/unit/test_agents.py`, and the
dashboard view on the **Agents** page.

## 1. The agents

| Role | What it really does | Uses |
|---|---|---|
| Manager | Plans the goal into tasks. For repairs, it picks the finding and starts the repair job. When verification fails it replans: another developer/tester attempt with the failure as feedback, or gives up | autonomy policy, repair steps |
| Research | Collects inventory facts, open findings, earlier repair attempts at the same finding, and long-term memory | database, memory |
| Repository analyst | Runs a sandboxed scan, or reuses one younger than 24 h. Reports result, coverage, confidence and findings | `scan_repository` |
| Architect | Profiles the managed clone: languages, frameworks, package managers, projects, CI and layout. Executes no code. Adds an optional local-AI summary | `build_profile`, Ollama |
| Security | Repository: counts open critical/high/secret findings. Patch: checks for secrets in added lines, new findings, sensitive paths, and that the patch is the one verified | secret rules, risk classifier |
| Developer | Asks the local model for minimal edits and applies them to a fresh copy of the clone | `develop_patch` |
| Tester | Rebuilds the patched tree from the stored contents, checks the pin and rescans it in the sandbox | `materialize`, `verify_patch` |
| Independent reviewer | Runs blocking checks: pinning, verification, security, no silenced warnings (`noqa`, `eslint-disable`, `@ts-ignore`…), no weakened or skipped tests, size. Adds an advisory local-model review, and records whether that model differs from the developer's | deterministic checks, Ollama |
| DevOps | Repository: reads CI workflows and the latest default-branch run (read-only GitHub). Patch: holds a rejected patch for a person, otherwise routes it through the autonomy policy (keep / ask / publish) | `route_proposal`, GitHub writer |
| Documentation | Writes the goal's report (`data/reports/agents/goal-<id>-<kind>.md`) from every message and records what was learned in long-term memory | |

On this machine there is one local generation model family (`qwen3:4b`, `syllora-qwen`). The
reviewer's AI opinion therefore usually comes from the same model as the developer's. The review
reports this (`independent_model: false`) rather than hiding it, and that opinion is advisory
only. Only the deterministic checks can block a patch.

## 2. Goals

- **`repo_review`**: research, then the scan and the CI inspection in parallel, then the
  architect and security in parallel, then the reviewer, then documentation.
- **`repair`**: the manager picks the finding, then research, developer and tester. If
  verification fails, the manager replans another developer/tester attempt (2 attempts in all).
  Then security, reviewer and DevOps, then documentation.

The daily cycle starts a `repair` goal for every repository where the policy allows preparing
patches, and one `agents` job runs all active goals.

Any `repo_review` and `repair` goal can also be started from the CLI or the dashboard.

What a repair may do is still decided only by the autonomy policy (`docs/AUTONOMY.md`). The
agents never loosen it:
- A real repository gets a local proposal or an approval request.
- Only the fixture is merged automatically.

## 3. Guarantees and how they are enforced

| Concern | Mechanism | Tested by |
|---|---|---|
| Real parallel execution | Up to `NEXUS_AGENT_CONCURRENCY` (default 3) tasks run at once as asyncio tasks; blocking work runs in threads | `test_independent_tasks_run_in_parallel…` (measured overlap) |
| Resource contention | Per-role limits: one Docker-heavy analyst or tester, one local-AI developer or reviewer | `test_role_limit_caps_concurrency` |
| Conflicting tasks | Exclusive locks on `clone:<repo>`, taken with the claim in one transaction. The job queue and agents also respect each other's use of a clone | `…locks_serialize`, `test_agents_and_jobs_never_share_a_clone` |
| Task ownership | A claim is compare-and-set (`ready` → `running`) with a lease. Only the owner can complete or fail the task, so a late result from a lost owner is dropped | `test_two_runtimes_never_run_a_task_twice`, `test_crashed_owner…` |
| Duplicate work | A goal's `active_key` is unique while it runs; a second request returns the active goal | `test_duplicate_goals…`, `test_duplicate_repair_goal…` |
| Duplicate messages | Unique `(goal, dedupe_key)`, so a retried task cannot send twice | `test_duplicate_goals_and_messages_are_idempotent` |
| Typed communication | Pydantic models with `extra="forbid"`, validated on send and on read; unknown types fail | same |
| Durable checkpoints | `AgentTask.checkpoint`. The developer does not ask the model again after a crash, the analyst reuses a finished scan, and DevOps never routes twice | `test_crash_mid_repair_resumes…` |
| Worker crash | An expired lease is re-run from its checkpoint (attempts permitting) and its locks are freed | `test_crashed_owner_is_recovered_from_checkpoint` |
| Retries | Transient errors back off (30 s × 2ⁿ). Permanent errors (policy, bad input, budget) fail at once and skip their dependants | `test_transient_failures…`, `test_dependencies_order…` |
| Timeouts | Per task. Async work is cancelled; thread work stops at its next safe point | `test_timeout_then_give_up` |
| Cancellation | `cancel` cancels the goal's unstarted tasks and interrupts running ones through the heartbeat | `test_cancel_goal…` |
| Budgets | AI calls per goal are reserved atomically before every model call; the goal also has a deadline | `test_ai_budget…`, `test_stop_file_and_deadline` |
| Emergency stop | `data/STOP`: no new task is claimed; running tasks stop at their next safe point | `test_stop_file_and_deadline` |
| Planning bugs | Waiting tasks that can never run fail the goal instead of hanging it | `test_unsatisfiable_dependencies…` |
| Audit | Goal created/finished, task started/succeeded/failed/timed-out/cancelled/recovered, cancel requests: all in the hash-chained audit log | `test_repair_goal_runs_every_agent…` (`audit.verify`) |

**Limits, stated plainly:**
- A timed-out thread (for example, a sandbox step) is not killed. It stops at its next safe point,
  and every sandbox step has its own timeout (`NEXUS_SANDBOX_TIMEOUT_S`).
- Per-role limits are counted from the database, so two runtimes started at the same instant
  can briefly exceed a limit by one. Locks, not limits, protect shared clones.
- Leases are wall-clock. When the PC sleeps (Modern Standby) longer than a lease, the task is
  treated as lost when the PC wakes: it is recovered and re-run from its checkpoint, and any
  model call it had paid for is charged again. This happened on 2026-12-06 (goal 2), and the
  goal still succeeded.
- The local 4B model echoes JSON input back. The architect therefore gives it the facts as plain
  lines, asks for `{"summary": …}`, and keeps the factual summary when the reply is empty, too
  long, or reads like reasoning.

## 4. Storage

| Table | Holds |
|---|---|
| `agent_goals` | kind, target, status, `active_key`, AI budget and use, deadline, summary |
| `agent_tasks` | role, step, status, dependencies, attempts, lease, resources, input, output, checkpoint |
| `agent_messages` | type, sender, recipient, validated payload, dedupe key |
| `agent_locks` | resource, owning task, expiry |

SQLite stays the authoritative store. Every change is a short transaction, the database runs in
WAL mode, and claims are compare-and-set, which is enough for one machine with a few concurrent
tasks. Nothing here needs a broker, and adding one would add a service to run and secure.

## 5. Using it

To ask an agent a question instead of giving it work, use the Chat page
([AGENT_CHAT](AGENT_CHAT.md)). Chat creates no goal or task.

```powershell
uv run nexus agents roles
```
```powershell
uv run nexus agents review qraftly --run
```
```powershell
uv run nexus agents repair nexus-sandbox-fixture --run
```
```powershell
uv run nexus agents status
```
```powershell
uv run nexus agents show 3
```
```powershell
uv run nexus agents cancel 3 --reason "not now"
```

API:

| Method | Path | |
|---|---|---|
| GET | `/api/agents` | every role's live state, recent goals |
| GET | `/api/agents/goals/{id}` | goal, tasks, messages |
| POST | `/api/agents/goals` | `{kind, repository, reason, rescan?, finding_id?}`; needs the token. Starts a worker |
| POST | `/api/agents/goals/{id}/cancel` | `{reason}`; needs the token |

The dashboard proxies through `/control/agents` (same origin only; the token is added
server-side).
