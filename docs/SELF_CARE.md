# Updates and self-repair

NEXUS can install a newer version of itself, and it can prepare fixes for its own crashes. Both are
on the dashboard page **Updates & self-repair** and in the terminal (`nexus update`,
`nexus problems`). By default it only looks and tells you.

Code: `backend/nexus/updater/`, `backend/nexus/maintenance/`. Tests: `tests/unit/test_updater.py`,
`tests/unit/test_self_care.py`, `apps/dashboard/e2e/self-care.spec.ts`.

## 1. Settings

| Setting | Values | Default |
|---|---|---|
| `NEXUS_SELF_UPDATE` | `off`; `notify`: check after the daily cycle and tell you; `install`: also install | `notify` |
| `NEXUS_SELF_REPAIR` | `off`; `notify`: list crashes and tell you; `prepare`: also prepare one fix a night | `notify` |
| `NEXUS_SELF_REPO` | The repository NEXUS comes from | `Nexus` |

An unknown value counts as `off`. During emergency STOP the daily part does nothing, and no update
or fix can start. The button **Check for updates** still works, because it only reads.

## 2. Which version may be installed

Only the newest commit of the default branch on GitHub, and only when all of this is true:

- GitHub confirms its signature. Merging a pull request on github.com signs the commit.
- Every GitHub check of that commit passed, and every check that the branch's protection rules
  require is among them. Right after a merge some have not started yet; then NEXUS waits. Without
  required checks on the branch nothing is installed.
- It follows directly from the installed version. Local commits or changed files block the update.

You install exactly the commit that was checked. If a newer one appears, you check again.

NEXUS never merges its own pull requests, so nothing reaches this PC that you did not merge.

## 3. What an update does

**Testing.** Nothing in the installation changes, and NEXUS keeps running:

1. Back up the database and test the backup.
2. Download the new version into `workspace\updates\<number>\source`.
3. Install its packages and build its dashboard there.
4. Open a copy of the database with it. The copy has its own STOP file.
5. Run all its tests.
6. Start its API and dashboard on spare ports and wait until both answer.

The tested copy does not get your settings, tokens or keys.

**Switching.** A small separate program does this, because NEXUS itself has to stop:

1. Start no new work and wait for running work to finish (up to 10 minutes). Then check everything
   again, including a SHA-256 of the tested files.
2. Stop the API and dashboard, and copy the database.
3. Set the old packages and dashboard aside, move the code forward and install.
4. Start NEXUS and wait until the API and dashboard answer.

If any step fails, or you press STOP before the new version starts, it goes back: old code, old
packages, old dashboard. The database is restored only if the new version had already started. After
a power cut, `start_nexus.ps1` (also run at sign-in) and the daily task finish going back first.
They recognise a cut-off update by the updater's process number and start time together, because
Windows may have given the number to another program since.

A version that failed once is not tried again by itself. You can still start it by hand.

| Status | Meaning |
|---|---|
| Not installed | The test failed. Nothing was changed |
| Rolled back | The switch failed. The old version is running again |
| Going back failed | See section 4. You also get a critical alert |

## 4. If going back fails

NEXUS may be stopped. Everything needed is in `workspace\updates\<number>\`: the reason in
`result.json`, the old version in `previous\` (`.venv`, dashboard folders, `nexus.db`), and
`from_sha` in `plan.json`. Try the automatic way again first. It continues where it stopped:

```powershell
scripts\windows\start_nexus.ps1
```

If that does not work, go back by hand. Put the old commit where it says `FROM_SHA`:

```powershell
git status
```
```powershell
git reset --keep FROM_SHA
```
```powershell
uv sync --frozen
```
```powershell
cd apps\dashboard; npm ci; npm run build; cd ..\..
```

Restore the database only if the new version had started (`"new_version_started": true` in
`result.json`): see [BACKUP_AND_RECOVERY](BACKUP_AND_RECOVERY.md). Then delete `data\UPDATING` and
run `scripts\windows\start_nexus.ps1`.

## 5. Problems NEXUS finds in itself

NEXUS reads its own log (`data\logs\nexus.jsonl`) for crashes in `backend/nexus`. The same exception
in the same function is one problem with a count. A missing network, GitHub, Docker or AI model is
not a problem of the code and is left out.

**Prepare a fix** starts a normal repair ([AUTONOMOUS_REPAIR](AUTONOMOUS_REPAIR.md)) on the NEXUS
repository: a patch in an isolated copy, tests in the Docker sandbox, security check, review. It
needs a recent scan of that repository and a policy that allows patches (mode 3 on **Autonomy &
approvals**). The page says what is missing.

- A change to NEXUS itself is never pushed without your approval, in any mode.
- NEXUS may not change its own safety code ([SECURITY_MODEL §7](SECURITY_MODEL.md)). Such a problem
  is listed, and a person fixes it.
- The NEXUS repository is public. The full crash message stays on this PC. The model and the pull
  request get only the exception type, the place in the code, and words that are already in the
  public source file.
- A fix reaches this PC only after you merged it and installed it as an update.

**Dismiss** hides a problem until it happens again.

## 6. Limits

- Updating needs Windows, `uv`, `npm`, 5 GB free disk space and a git checkout on the default branch.
- The first version with this feature has to be installed by hand ([DEPLOYMENT §4](DEPLOYMENT.md)).
- Settings in `.env`, scheduled tasks and the PC's own programs are not updated.
- Only crashes are found. A wrong result without a crash is not.
