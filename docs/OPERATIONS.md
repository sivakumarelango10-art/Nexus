# NEXUS AI — operations index

This guide used to hold all operational material. On 2026-12-07 it was split into focused
documents; this page maps the old sections to them and keeps the daily command table.

| Old section | Now in |
|---|---|
| 1. Prerequisites | [INSTALLATION](INSTALLATION.md) |
| 2. Configuration | [CONFIGURATION](CONFIGURATION.md) |
| 3a. Scheduled daily cycle, missed and interrupted runs, recovery | [SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md) |
| 3b. Backups, restore drill, restoring the live database | [BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md) |
| 3c. Failure notifications and channels | [NOTIFICATIONS](NOTIFICATIONS.md) |
| 4. Dashboard and sign-in startup | [DEPLOYMENT](DEPLOYMENT.md) and [3D_COMMAND_CENTRE](3D_COMMAND_CENTRE.md) |
| 4a. API authentication and token rotation | [APPROVAL_AND_SECURITY](APPROVAL_AND_SECURITY.md) |
| 5. Verification | [TESTING_AND_QA](TESTING_AND_QA.md) |
| 6. Troubleshooting | [TROUBLESHOOTING](TROUBLESHOOTING.md) |

Administrators should start with the [ADMIN_GUIDE](ADMIN_GUIDE.md).

## 3. Daily operation

| Task | Command |
|---|---|
| Health of the whole platform | `uv run nexus doctor` (`--json`, `--no-probe`) |
| Plan and run today's cycle | `uv run nexus cycle` (plans, then runs the worker until idle) |
| Inspect queue / run it | `uv run nexus jobs`, `uv run nexus worker` |
| Scan state of every repository | `uv run nexus fleet` |
| Emergency stop (also cancels queued) | `uv run nexus stop --cancel` |
| Resume | `uv run nexus resume --reason "…" --confirm` |
| Repair one finding (no writes) | `uv run nexus repair REPO --finding N --dry-run` |
| Merge PRs whose checks finished | `uv run nexus merge-pending` |
| Ideas / create a project | `uv run nexus ideas generate`, `uv run nexus create` (asks for approval first) |
| Prove the full loop on the fixture | `uv run nexus fixture e2e` |
| Verify the audit hash chain | `uv run nexus audit-verify` |
| Autonomy: modes, effective policy | `uv run nexus autonomy modes`, `uv run nexus autonomy show [repo]` |
| Autonomy: change (reason required) | `uv run nexus autonomy set-global …`, `uv run nexus autonomy set REPO …` |
| Actions waiting for you | `uv run nexus approvals`, `… approve ID --reason …`, `… reject ID --reason …` |
| Kill switch | `uv run nexus autonomy kill --reason …` |
| Agents: roles, goals | `uv run nexus agents roles`, `… status`, `… show ID` |
| Agents: start / run / cancel | `uv run nexus agents review REPO [--rescan] [--run]`, `… repair REPO [--finding ID] [--run]`, `… run`, `… cancel ID --reason …` |
| Memory | `uv run nexus memory stats`, `… search QUERY [--repo R]`, `… list`, `… add --kind instruction --text …`, `… correct ID --text … --reason …`, `… forget ID --reason …`, `… reindex` |
| Back up / verify a backup | `uv run nexus backup [--keep N]`, `uv run nexus backup --verify-restore` |
| Dependency cache | `uv run nexus cache status\|prune\|clear` |
| Notifications | `uv run nexus notify list\|ack\|test\|deliver` |
| AI providers | `uv run nexus ai status`, `uv run nexus ai ask "…" [--public]` |
