"""Read-only evidence for a scheduled daily cycle (acceptance criterion 23). Prints JSON.

Usage: uv run python scripts/cycle_evidence.py

Opens the database read-only, reads the scheduler log and the Windows task's settings. Changes
nothing. The output can contain repository names: keep it local, do not commit it raw.
"""
import contextlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
db = sqlite3.connect(f"file:{ROOT / 'data/database/nexus.db'}?mode=ro", uri=True)
db.row_factory = sqlite3.Row
out: dict = {}

_TASK_QUERY_PS = (
    "$t=Get-ScheduledTask -TaskName 'NEXUS AI daily cycle'; $i=$t|Get-ScheduledTaskInfo; "
    "[pscustomobject]@{last=$i.LastRunTime.ToString('o'); result=$i.LastTaskResult; "
    "next=$i.NextRunTime.ToString('o'); missed=$i.NumberOfMissedRuns; state=[string]$t.State; "
    "ac_only=$t.Settings.DisallowStartIfOnBatteries; "
    "stop_batt=$t.Settings.StopIfGoingOnBatteries; "
    "wake=$t.Settings.WakeToRun; multi=[string]$t.Settings.MultipleInstances; "
    "limit=$t.Settings.ExecutionTimeLimit; trigger=$t.Triggers[0].StartBoundary} "
    "| ConvertTo-Json"
)
ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
if ps_exe:
    # Fixed local PowerShell executable and static query script; no untrusted input, no shell.
    r = subprocess.run(  # noqa: S603 - resolved local PowerShell binary with static script
        [ps_exe, "-NoProfile", "-Command", _TASK_QUERY_PS],
        capture_output=True,
        text=True,
    )
    out["task"] = (
        json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else r.stderr[-400:]
    )
else:
    out["task"] = "powershell executable not found"

log_text = (ROOT / "data/logs/scheduler.log").read_text(encoding="utf-8", errors="replace")
out["wrapper_cycle_markers"] = [
    json.loads(line)
    for line in log_text.splitlines()
    if line.startswith("{") and '"cycle"' in line
][-4:]

runs = [dict(r) for r in db.execute("select * from cycle_runs order by id desc limit 3")]
for r_ in runs:
    with contextlib.suppress(ValueError):
        r_["summary"] = json.loads(r_["summary"] or "{}")
out["cycle_runs"] = runs
latest = runs[0] if runs else None
if latest:
    start = latest["started_at"]
    out["jobs_since_start"] = [dict(r) for r in db.execute(
        "select kind, status, count(*) n, sum(attempts) attempts from jobs where created_at >= ? "
        "group by 1, 2", (start,))]
    out["running_or_queued_now"] = [dict(r) for r in db.execute(
        "select id, kind, target, status, attempts from jobs where status in "
        "('running','queued','retry')")]
    out["notifications_since_start"] = [dict(r) for r in db.execute(
        "select n.id, n.category, n.severity, n.title, d.channel, d.status, d.attempts "
        "from notifications n left join notification_deliveries d on d.notification_id = n.id "
        "where n.created_at >= ? order by n.id", (start,))]
    out["audit_since_start"] = [dict(r) for r in db.execute(
        "select action, count(*) n from audit_logs where created_at >= ? group by 1",
        (start.replace(" ", "T"),))]
    out["scans_since_start"] = [dict(r) for r in db.execute(
        "select status, count(*) n from repository_scans where started_at >= ? group by 1",
        (start,))]
    out["agent_goals_since_start"] = [dict(r) for r in db.execute(
        "select kind, status, count(*) n from agent_goals where created_at >= ? group by 1, 2",
        (start,))]
    out["duplicate_cycle_rows_for_slot"] = db.execute(
        "select count(*) from cycle_runs where scheduled_slot = ?",
        (latest["scheduled_slot"],)).fetchone()[0]
print(json.dumps(out, indent=1, default=str))
