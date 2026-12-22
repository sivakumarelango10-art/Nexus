# Backup and recovery

## 1. What is backed up

Everything NEXUS knows is in one SQLite database, `data/database/nexus.db`: repositories, scans,
findings, jobs, repairs, approvals, agents, memory, notifications and the audit hash chain.
Backups contain **no** API keys or tokens; those live in `.env` and Windows Credential Manager.
They do contain repository names and findings, so keep them private.

Not in the database, and not backed up by NEXUS:
- `.env`: keep your own copy.
- Credential Manager entries: re-create them with `nexus keys set`.
- `workspace/` clones and Docker cache volumes: re-created on the next scan.
- `data/logs`.

## 2. Taking backups

- **Automatic:** every cycle backs up before doing any work
  ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)). A failed backup raises a `backup_failed`
  alert and the cycle continues.
- **Manual:**
  ```powershell
  uv run nexus backup
  ```
  Add `--keep N` to keep a different number.
- **How:**
  - SQLite's online backup API takes a consistent snapshot while the API and worker keep
    writing (tested at about 200 writes per second).
  - Each copy must pass `PRAGMA integrity_check` before it is kept.
  - A copy that fails partway is deleted, never left looking like a backup.
- **Where:** `data/backups/nexus-YYYYMMDD-HHMMSS.db` (UTC, git-ignored). It's the same disk as
  the database, so copy the folder somewhere else now and then.
- **Retention:** the newest `NEXUS_BACKUP_KEEP` (14) are kept. Only files named exactly
  `nexus-YYYYMMDD-HHMMSS.db` are ever deleted.
- `data/backups/pre-migration/` holds copies taken before schema changes. Rotation never touches
  them.

## 3. Verifying a backup (restore drill)

```powershell
uv run nexus backup --verify-restore
```
The drill never modifies the live database or the backup file. It copies the newest backup into a
temporary directory, opens it as a NEXUS database, and checks:
- `PRAGMA integrity_check`;
- the audit hash chain;
- row counts per table against the live database. A live table smaller than the backup means
  data was lost after the backup.

The result is written to the audit log (`db.restore_verified`). `nexus doctor` shows the age of
the newest backup.

**Evidence, 2026-12-07:**

| Step | Result |
|---|---|
| `nexus backup` | `nexus-20261207-045145.db`, 1.8 MB, 9 kept, none removed |
| `nexus backup --verify-restore` | integrity `ok`, audit chain ok (501 entries), 21 tables, 3,294 rows, no live table smaller than the backup |
| NEXUS started against a restored copy in a separate scratch folder (`NEXUS_DATABASE_URL=sqlite:///…/restored.db`) | `nexus status` connected; `nexus audit-verify`: chain OK (501 entries) |
| `nexus doctor --no-probe` against the restored copy | every section evaluated; database OK; queue, fleet, agents, memory and notifications read correctly from the restored data |

The scratch copy was deleted afterwards. The live database was not stopped or modified.

### Checking an older backup by hand

```powershell
$tmp = Join-Path $env:TEMP "nexus-restore-check"
New-Item -ItemType Directory -Force $tmp | Out-Null
Copy-Item data\backups\nexus-YYYYMMDD-HHMMSS.db "$tmp\restored.db"
$env:NEXUS_DATABASE_URL = "sqlite:///$($tmp -replace '\\','/')/restored.db"
uv run nexus audit-verify; uv run nexus doctor --no-probe
Remove-Item Env:NEXUS_DATABASE_URL; Remove-Item -Recurse -Force $tmp
```

## 4. Restoring the live database

Do this only when the live database is damaged or lost: `nexus doctor` reports `database FAIL`,
or a cycle stopped with a `db_integrity` alert.

1. Stop everything that writes:
   ```powershell
   uv run nexus stop --cancel
   ```
   ```powershell
   Get-ScheduledTask 'NEXUS AI daily cycle' | Stop-ScheduledTask
   ```
   Then close the API (port 8765) and any `nexus worker` window. `scripts\windows\start_nexus.ps1
   -CheckOnly` tells you whether the API is still up.
2. Move the current database aside **with its `-wal` and `-shm` files**. A leftover WAL file
   would be replayed into the restored database and corrupt it.
   ```powershell
   $stamp = Get-Date -Format yyyyMMdd-HHmmss
   New-Item -ItemType Directory -Force "data\database\pre-restore-$stamp" | Out-Null
   Move-Item data\database\nexus.db* "data\database\pre-restore-$stamp\"
   ```
3. Copy the backup in and verify it:
   ```powershell
   Copy-Item data\backups\nexus-YYYYMMDD-HHMMSS.db data\database\nexus.db
   ```
   ```powershell
   uv run nexus audit-verify
   ```
4. Resume and restart:
   ```powershell
   uv run nexus resume --reason "verified recovery" --confirm
   ```
   ```powershell
   scripts\windows\start_nexus.ps1
   ```
   Jobs that were running when the backup was taken are re-queued when their leases expire.
   Work done after the backup (scans, alerts) is redone by the next cycle. Pull requests opened
   after the backup still exist on GitHub and are picked up again by `merge-pending`.

Keep the `pre-restore-*` folder until you are sure the restore is good.

## 5. Recovering from other failures

| Failure | Recovery |
|---|---|
| Cycle interrupted (restart, crash) | Automatic re-queue of its jobs; run `uv run nexus cycle` ([SCHEDULER_OPERATIONS §5](SCHEDULER_OPERATIONS.md#5-missed-and-interrupted-runs)) |
| Scheduled run missed | `uv run nexus cycle`, or the guarded `nexus health-check --recover` |
| Worker died mid-job | Lease expiry re-queues it; `uv run nexus worker` |
| Docker down during a cycle | Scans are postponed without spending retries; they run on the next cycle or worker run |
| Dependency cache corrupted | Detected on install, the cache volume is wiped and the step retried without it; `uv run nexus cache clear` does it by hand |
| Audit chain broken | `nexus audit-verify` names the first bad entry. Restore from the last backup whose chain verifies |
| Emergency stop left on | `uv run nexus resume --reason "…" --confirm` |

## 6. Settings

| Setting | Default |
|---|---|
| `NEXUS_BACKUP_KEEP` | 14 |
| `NEXUS_DATA_DIR` | `./data` |
| `NEXUS_DATABASE_URL` | `sqlite:///data/database/nexus.db` |
