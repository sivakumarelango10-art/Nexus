# Release notes

NEXUS has no tagged releases yet. The version in `pyproject.toml` is `0.1.0`. A release is a
verified commit on `main`: every gate in [TESTING_AND_QA §1](TESTING_AND_QA.md) passes on that
commit and CI is green for it. The full change history is in [CHANGELOG](../CHANGELOG.md).
These notes summarise it for someone upgrading or deciding whether to rely on NEXUS.

## 2026-12-07: unattended operation and completion audit

The first real scheduled cycle (2026-12-07, a catch-up of the 02:00 slot once the PC was back on
mains power) found that the unattended path had gaps. Docker Desktop was not running, so most
fleet rescans were stored as failed scans while the cycle still reported success. This release
fixes those gaps, adds the tools to see them, and completes the documentation.

### What's new

| Area | Change | Docs |
|---|---|---|
| Daily cycle | Docker is checked (and Docker Desktop started) before the worker runs. Scans that cannot run are **postponed** instead of being stored as failed. Exit code 2 means "finished with work postponed". | [SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md) |
| Daily cycle | The scheduled task runs through `run_nexus_task.ps1`, so its *Last Run Result* is the NEXUS exit code and the log stays UTF-8 | same |
| Diagnostics | `nexus doctor` and `GET /api/diagnostics`: one read-only health report. The dashboard Overview shows it as the **Platform health** panel. | [ADMIN_GUIDE](ADMIN_GUIDE.md) |
| Notifications | New events: a repair failed or was rolled back, a pull request was opened, a pull request was merged | [NOTIFICATIONS](NOTIFICATIONS.md) |
| Audit | `nexus audit-log`: read the audit history, filtered by action, target or actor (read-only) | [APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md) |
| Sandbox | Shared dependency cache for npm, pnpm and pip, used only by installs in which no repository code runs. Its size cap is now enforced after every cycle. | [DOCKER_SANDBOX](DOCKER_SANDBOX.md) |
| AI routing | A circuit breaker per provider for outages; 429 back-off grows from 60 s up to 15 min; local-model limits suited to a 4 GB GPU | [AI_PROVIDER_ROUTING](AI_PROVIDER_ROUTING.md) |
| Project creator | All three templates are now built and tested in the real sandbox (`pytest -m docker`) | [PROJECT_CREATOR](PROJECT_CREATOR.md) |
| 3D command centre | A new release gate: the scene follows a backend event that the page did not cause, over SSE, with no reload | [3D_COMMAND_CENTRE](3D_COMMAND_CENTRE.md) |
| CI | Every GitHub Action is pinned to a commit SHA, and checkout no longer keeps the token | [SECURITY_AUDIT](SECURITY_AUDIT.md) |

### Fixes

- **Scheduled runs:** after any `git pull` or `pyproject.toml` change, the 02:00 cycle and the
  sign-in health check would have failed before starting. Their `uv run` tried to reinstall NEXUS
  while the running API held `nexus.exe`. They now run with `--no-sync`. Upgrade with NEXUS
  closed ([DEPLOYMENT §4](DEPLOYMENT.md)).
- **Security:** a repository could ship its own `.nexus/` folder and get code run during
  NEXUS's scanner-tool install. The sandbox copy now discards that folder, and the install runs
  isolated (`python -I` from `/tmp`).
- A discovery run killed mid-way stayed "running" forever. It is now recorded as
  `interrupted`, and the health check closes runs abandoned for over 3 hours. Found in the
  Workflow Q recovery drill.
- The Node + TypeScript project template's `npm test` failed on Node 22 (`node --test test/`).
  Found by the new sandbox tests.
- `qwen3` printed its hidden reasoning into answers. `nexus ai ask` crashed when no provider
  could answer.
- Typographic dashes in project names were rejected.
- The visual regression gate was too loose to notice a new panel on the dark theme. It is now
  stricter (0.05 colour threshold, 0.2% of pixels).

Also in this release (dated 2026-12-06/07 in the changelog): approvals that survive failures,
fleet scan state (`nexus fleet`), long-term memory, multi-agent orchestration, autonomy modes
1–5 with the approval workflow and kill switch, and the scan coverage model.

### Documentation

The documentation now has one page per subject. Renamed (update any bookmarks):
`MULTI_AGENT` → [AGENT_SYSTEM](AGENT_SYSTEM.md), `MEMORY` → [MEMORY_SYSTEM](MEMORY_SYSTEM.md),
`AI_PROVIDER_STRATEGY` → [AI_PROVIDER_ROUTING](AI_PROVIDER_ROUTING.md), `HYBRID_DEPLOYMENT` →
[DEPLOYMENT](DEPLOYMENT.md). `OPERATIONS` is now an index that points to the new pages.
New: [INSTALLATION](INSTALLATION.md), [CONFIGURATION](CONFIGURATION.md),
[ADMIN_GUIDE](ADMIN_GUIDE.md), [APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md),
[DOCKER_SANDBOX](DOCKER_SANDBOX.md), [SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md),
[BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md), [NOTIFICATIONS](NOTIFICATIONS.md),
[PROJECT_CREATOR](PROJECT_CREATOR.md), [3D_COMMAND_CENTRE](3D_COMMAND_CENTRE.md),
[API_REFERENCE](API_REFERENCE.md) (generated from the code by
`scripts/gen_api_reference.py`), [TROUBLESHOOTING](TROUBLESHOOTING.md),
[TESTING_AND_QA](TESTING_AND_QA.md), [ACCEPTANCE_MATRIX](ACCEPTANCE_MATRIX.md) and this page.

### Upgrading

Follow [DEPLOYMENT §4](DEPLOYMENT.md). The database change is additive and applied automatically
when the database opens: nothing is dropped or rewritten. Because the scheduled task's command
changed, run `scripts\windows\update_task_action.ps1` once. It changes only the command, never
the triggers or the mains-power condition.

### Known limitations

These are open, not hidden. Each one is tracked in the [ACCEPTANCE_MATRIX](ACCEPTANCE_MATRIX.md).

- **Email and Telegram notifications have never sent a real message.** They are not configured
  here (owner credentials are needed). Desktop notifications are verified.
- **Creating a real repository** with the project creator waits for the owner's decision on
  approval #3. The templates themselves are verified in the sandbox.
- **An on-time 02:00 cycle has not been observed yet.** The only scheduled cycle so far was the
  catch-up after a slot that was skipped on battery, as designed. The task only runs on mains
  power, and NEXUS never changes that.
- Real repositories other than the private test fixture are read-only: NEXUS proposes repairs
  there and never writes without approval. Merges into real repositories always need approval.
- The Playwright UI gates and the Docker sandbox tests run on this PC, not in CI.
- No remote access has been set up or tested ([DEPLOYMENT §3](DEPLOYMENT.md)).

### Verifying this release

Run the checklist in [TESTING_AND_QA §1](TESTING_AND_QA.md) on the release commit. The results
recorded for this release are in [TESTING_AND_QA §2](TESTING_AND_QA.md) and
[FINAL_COMPLETION_REPORT](FINAL_COMPLETION_REPORT.md).
