# Administrator guide

For the person who owns the NEXUS installation. Day-to-day use of the dashboard is in the
[USER_GUIDE](USER_GUIDE.md). This page covers keeping NEXUS healthy and in control.

## 1. Where everything is

| What | Where |
|---|---|
| Code | `F:\Nexus` (public repository `sivakumarelango10-art/Nexus`) |
| Settings | `.env` (never committed). Secrets in Windows Credential Manager (`nexus keys`). |
| Database | `data\database\nexus.db` (SQLite, WAL) |
| Backups | `data\backups\` (14 kept) |
| Logs | `data\logs\`: `scheduler.log` (task wrapper lines), `scheduler-cycle.log`, `scheduler-health-check.log`, `api.log`, `dashboard.log`, `startup.log` |
| Reports, evidence | `data\reports\`, `data\evidence\` |
| Clones of scanned repositories | `workspace\repositories\` (re-created on demand) |
| Emergency stop flag | `data\STOP` |
| Scheduled tasks | Task Scheduler: *NEXUS AI daily cycle*, *NEXUS AI health check* |
| Docker volumes | `nexus-work-*` (per scan, removed after), `nexus-cache-{npm,pnpm,pip}-v1` |

## 2. Routine

**Daily, about one minute.** Open the dashboard Overview: the *Platform health* panel lists
anything that isn't OK, with the next step. Or run:
```powershell
uv run nexus doctor
```
Then check *Notifications* and *Autonomy & approvals* → *Waiting for you*.

**Weekly:**
- Decide pending approvals (new projects, PRs, merges).
- Glance at `uv run nexus fleet` for repositories that haven't had a fresh scan.
- Check `uv run nexus cache status` if disk space is tight.

**Monthly:**
- Copy `data\backups` off this disk.
- Run the restore drill: `uv run nexus backup --verify-restore`.
- Re-run the security audit ([SECURITY_AUDIT](SECURITY_AUDIT.md), last section).
- Review `uv run nexus audit-log --action autonomy.` for policy changes.

## 3. Control

| Task | How | Details |
|---|---|---|
| Stop everything now | dashboard **Emergency stop**, or `uv run nexus stop --cancel` | [APPROVAL_AND_SECURITY §4](APPROVAL_AND_SECURITY.md) |
| Decide an approval | `uv run nexus approvals approve ID --reason "…"` | §3 there |
| Change what NEXUS may do | `uv run nexus autonomy set REPO --mode N --reason "…"` | [AUTONOMY](AUTONOMY.md) |
| Let NEXUS write to a repository | add it to `NEXUS_WRITE_ALLOWLIST` **and** raise its mode; merges still need you | [CONFIGURATION](CONFIGURATION.md) |
| Check what happened | `uv run nexus audit-log`, `uv run nexus audit-verify` | §5 there |
| Teach NEXUS a rule | `uv run nexus memory add --kind instruction --text "…"` | [MEMORY_SYSTEM](MEMORY_SYSTEM.md) |

## 4. Keys and tokens

- **Add or replace an AI key:** `uv run nexus keys set GEMINI_API_KEY_01`. Never add keys to get
  around a rate limit. Each slot must be a separately entitled project or organisation
  ([AI_PROVIDER_ROUTING §2](AI_PROVIDER_ROUTING.md)).
- **Rotate the API control token:** see [APPROVAL_AND_SECURITY §6](APPROVAL_AND_SECURITY.md).
- **GitHub:** NEXUS uses your `gh` login. `gh auth status` checks it, and `gh auth refresh`
  renews it.
- **If a secret leaked:** revoke it at the provider first, then replace it with `nexus keys set`.
  NEXUS never logs secrets, but check `uv run nexus audit-log` for what ran while it was exposed.

## 5. Power, scheduling and the PC

The daily cycle runs at 12:10 AM IST **on mains power only**; keep the laptop plugged in overnight.
NEXUS never changes the task's power settings or Windows power plans. If a run is missed, the
health check reports it and the next run catches up. Details:
[SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md).

## 6. Upgrades, backups and recovery

- Upgrade: [DEPLOYMENT §4](DEPLOYMENT.md).
- Back up, verify, restore: [BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md).
- Interrupted or missed cycles, stuck jobs: [SCHEDULER_OPERATIONS §5–6](SCHEDULER_OPERATIONS.md).
- Anything else: [TROUBLESHOOTING](TROUBLESHOOTING.md).

## 7. Data retention

| Data | Kept |
|---|---|
| Database backups | newest 14 (`NEXUS_BACKUP_KEEP`) |
| Acknowledged notifications | 90 days (`NEXUS_NOTIFY_RETENTION_DAYS`); unacknowledged forever |
| Logs | rotated by each cycle |
| Audit log | forever; it is hash-chained, so never delete entries |
| Memory | until corrected or forgotten (`nexus memory forget ID --reason …`) |
| Scan history and findings | forever (history is never overwritten) |

## 8. Release verification

Before relying on a new version, run the release checklist in [TESTING_AND_QA §1](TESTING_AND_QA.md)
and read the [RELEASE_NOTES](RELEASE_NOTES.md).
