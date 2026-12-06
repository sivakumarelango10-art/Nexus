"""Serve the real NEXUS API over a seeded temporary database for dashboard E2E tests.

usage: python -m nexus.devtools.e2e_server --port 8799 [--data-dir DIR]
The data is synthetic but every response comes from the real API code paths.
"""

from __future__ import annotations

import argparse
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import uvicorn

from nexus import audit
from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import (
    Approval,
    CycleRun,
    Job,
    Notification,
    NotificationDelivery,
    ProjectIdea,
    RepairJob,
    Repository,
    RepositoryPolicy,
    RepositoryScan,
    ScanFinding,
    SystemState,
)
from nexus.db.session import Database
from nexus.orchestrator.cycle import MONITOR_KEY

OWNER = "nexus-e2e"
REPOS = [
    ("atlas-web", "web_application", "TypeScript", 96),
    ("orbit-api", "backend_system", "Python", 88),
    ("lumen-ai", "ai_application", "Python", 74),
    ("hydra-3d", "three_d_application", "TypeScript", 91),
    ("nexus-sandbox-fixture", "backend_system", "Python", 100),
    ("ledger-cli", "backend_system", "Python", None),
]


# Test-only token shared with playwright.config.ts; never a real credential.
E2E_TOKEN = "nexus-e2e-token"  # noqa: S105


def _scan_summary(health: int, partial: bool) -> dict[str, object]:
    categories = {"install": "passed", "lint": "passed", "typecheck": "passed",
                  "test": "skipped" if partial else "passed", "build": "not_applicable",
                  "security": "passed"}
    return {"counts": {}, "total": 0 if health == 100 else 1, "raw_health": health,
            "result": "partial" if partial else "clean" if health == 100 else "findings",
            "coverage": 0.95 if partial else 1.0, "confidence": "medium" if partial else "high",
            "checks": {"applicable": 20, "completed": 19 if partial else 20,
                       "skipped": 1 if partial else 0, "timed_out": 0,
                       "failed_prerequisites": []},
            "categories": categories}


def seed(settings: Settings, db: Database) -> None:
    now = datetime.now(UTC)
    with db.session() as s:
        for i, (name, category, lang, health) in enumerate(REPOS, start=1):
            repo = Repository(id=i, full_name=f"{OWNER}/{name}", name=name, owner=OWNER,
                              html_url=f"https://github.com/{OWNER}/{name}",
                              visibility="private" if i % 3 == 0 else "public",
                              is_private=i % 3 == 0, is_fork=False, is_archived=False,
                              default_branch="main", primary_language=lang, category=category,
                              health_score=health, open_pr_count=i % 2, open_issues=i)
            s.add(repo)
            s.flush()
            if health is None:
                continue
            partial = name == "hydra-3d"  # one incomplete scan: shown as partial, not clean
            scan = RepositoryScan(repository_id=repo.id,
                                  status="partial" if partial else "succeeded",
                                  head_sha="a" * 40, health_score=health,
                                  summary=_scan_summary(health, partial), finished_at=now)
            s.add(scan)
            s.flush()
            if health < 100:
                s.add(ScanFinding(scan_id=scan.id, repository_id=repo.id, tool="ruff",
                                  rule="F821", severity="high", confidence="probable",
                                  category="lint", message="Undefined name `totl`",
                                  path="calc/stats.py", line=9, fingerprint=f"fp{i}"))
        for kind, target, status, minutes in (
                ("discover", None, "succeeded", 30),
                ("scan", f"{OWNER}/atlas-web", "succeeded", 20),
                ("repair", f"{OWNER}/nexus-sandbox-fixture", "succeeded", 12),
                ("merge_pending", None, "succeeded", 8),
                ("scan", f"{OWNER}/lumen-ai", "running", 1),
                ("scan", f"{OWNER}/orbit-api", "queued", 0)):
            s.add(Job(kind=kind, target=target, status=status, attempts=1 if status != "queued"
                      else 0, updated_at=now - timedelta(minutes=minutes),
                      lease_expires_at=now + timedelta(hours=1) if status == "running" else None))
        s.add(RepairJob(repository_id=5, status="merged", risk_tier="low",
                        risk_reasons=["small change (1 files, 2 lines), no sensitive paths"],
                        explanation="Use the defined variable `total`.",
                        diff="--- a/calc/stats.py\n+++ b/calc/stats.py\n@@ -8 +8 @@\n"
                             "-    return totl / len(values)\n+    return total / len(values)\n",
                        pr_url=f"https://github.com/{OWNER}/nexus-sandbox-fixture/pull/1",
                        merge_sha="b" * 40, model="qwen3:4b",
                        gate={"reasons": ["all merge conditions satisfied"]},
                        verification={"passed": True}))
        s.add(ProjectIdea(name="habit-forge", title="Habit Forge", template="python-cli",
                          score=4.3, score_reasons=["usefulness 5, novelty 4, fit 4"],
                          roadmap=["MVP tracker", "Reminders"], payload={}))
        # Autonomy: one repository policy and approvals in each state the page shows.
        s.add(RepositoryPolicy(full_name=f"{OWNER}/lumen-ai", mode=3, operations={},
                               updated_by="e2e"))
        waiting = RepairJob(repository_id=1, status="awaiting_approval", risk_tier="medium",
                            risk_reasons=["dependency manifest: package.json"],
                            explanation="Pin the vulnerable dependency to a patched version.",
                            diff="--- a/package.json\n+++ b/package.json\n@@ -4 +4 @@\n"
                                 '-    "next": "15.0.0"\n+    "next": "15.0.4"\n',
                            diff_hash="c" * 64, base_sha="a" * 40,
                            patch={"package.json": "{}"}, verification={"passed": True})
        s.add(waiting)
        s.flush()
        expires = now + timedelta(days=7)
        s.add(Approval(kind="open_pr", repository=f"{OWNER}/atlas-web", subject_id=waiting.id,
                       subject_key="fp1", pin="c" * 64, risk_tier="medium",
                       title="Open a PR fixing npm-audit vuln:next in package.json",
                       details={"category": "dependency", "files": 1, "lines": 2,
                                "why": ["mode 4 (controlled): allow",
                                        "risk medium is above the automatic limit (low)"]},
                       requested_by="repair", expires_at=expires,
                       created_at=now - timedelta(minutes=5)))
        s.add(Approval(kind="create_repo", repository=f"{OWNER}/habit-forge", subject_id=1,
                       subject_key="idea:1", pin="habit-forge",
                       title="Create private repository habit-forge",
                       details={"title": "Habit Forge", "template": "python-cli",
                                "score": 4.3, "visibility": "private"},
                       requested_by="creator", expires_at=expires,
                       created_at=now - timedelta(minutes=4)))
        s.add(Approval(kind="merge", repository=f"{OWNER}/nexus-sandbox-fixture",
                       subject_id=1, pin="d" * 40, risk_tier="low",
                       title="Merge NEXUS PR #1 in nexus-sandbox-fixture", details={},
                       status="rejected", requested_by="repair", decided_by="e2e",
                       decided_at=now - timedelta(minutes=2), reason="wait for the release",
                       expires_at=expires, created_at=now - timedelta(minutes=3)))
        audit.append(s, "e2e", "seeded", None, {"repos": len(REPOS)})
        s.add(CycleRun(trigger="scheduled", status="succeeded", pid=1,
                       started_at=now - timedelta(hours=10), heartbeat_at=now - timedelta(hours=9),
                       finished_at=now - timedelta(hours=9),
                       summary={"jobs": {"succeeded": 6, "failed": 0}}))
        s.add(CycleRun(trigger="scheduled", status="interrupted", pid=2,
                       started_at=now - timedelta(days=1, hours=10),
                       heartbeat_at=now - timedelta(days=1, hours=9, minutes=40),
                       finished_at=now - timedelta(days=1, hours=2),
                       error="the cycle process ended without finishing"))
        # Missed-run monitoring began two days ago (see the slot set up in main()).
        s.add(SystemState(key=MONITOR_KEY, value=(now - timedelta(days=2)).isoformat()))
        seeded = [
            ("security_issue", "CRITICAL", "1 critical issue(s) in atlas-web",
             "npm-audit vuln:next (package.json)", f"{OWNER}/atlas-web", None, ["sent"], 0),
            ("cycle_missed", "ERROR", "Scheduled cycle did not run",
             "No cycle started between 02:00 and 08:00 local time.", None, None, ["failed"], 0),
            ("scan_failed", "WARNING", "Scan failed: orbit-api",
             "SandboxError: docker is not running", f"{OWNER}/orbit-api", 6, ["pending"], 3),
            ("cycle_completed", "SUCCESS", "Nightly cycle completed",
             "6 jobs succeeded, 0 failed, 0 retried.", None, None, [], 0),
        ]
        for i, (category, severity, title, message, repo, job_id, sends, extra) in enumerate(
                seeded):
            n = Notification(category=category, severity=severity, title=title, message=message,
                             source="e2e", repository=repo, job_id=job_id,
                             dedupe_key=f"e2e:{i}", occurrences=1 + extra,
                             created_at=now - timedelta(minutes=10 * (i + 1)),
                             last_seen_at=now - timedelta(minutes=10 * (i + 1)),
                             acknowledged_at=now if category == "cycle_completed" else None,
                             acknowledged_by="e2e" if category == "cycle_completed" else None)
            s.add(n)
            s.flush()
            for status in sends:
                s.add(NotificationDelivery(notification_id=n.id, channel="desktop",
                                           status=status, attempts=1,
                                           # a retry that is not due yet: stays "pending"
                                           next_attempt_at=now + timedelta(days=1),
                                           last_error="toast failed" if status != "sent"
                                           else None))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()
    data_dir = Path(args.data_dir or tempfile.mkdtemp(prefix="nexus-e2e-"))
    # A scheduled slot 8 h ago that never ran: past the 6 h grace, inside the 18 h catch-up.
    slot_local = datetime.now().astimezone() - timedelta(hours=8)
    settings = Settings.load(env={"NEXUS_DATA_DIR": str(data_dir), "NEXUS_GITHUB_OWNER": OWNER,
                                  "OLLAMA_BASE_URL": "http://127.0.0.1:9",
                                  "NEXUS_API_TOKEN": E2E_TOKEN,
                                  "NEXUS_WRITE_ALLOWLIST": "atlas-web",
                                  "NEXUS_CYCLE_TIME": f"{slot_local:%H:%M}",
                                  "NEXUS_CYCLE_GRACE_HOURS": "6",
                                  "NEXUS_CYCLE_CATCHUP_HOURS": "18"},
                             root=data_dir)
    db = Database(settings.database_url)
    db.create_all()
    seed(settings, db)
    launches: list[int] = []

    def fake_recovery(_settings: Settings) -> int:
        """E2E never runs a real cycle: record the request instead."""
        launches.append(1)
        return 4242

    # No background health loop: it would add missed-run alerts at a time that depends on the
    # clock, and the dashboard tests assert exact counts.
    def fake_worker(_settings: Settings, _db: Database) -> int:
        """E2E never starts a real worker: an approved action stays queued."""
        return 4343

    uvicorn.run(create_app(settings, db, health_interval_s=0, recovery_launcher=fake_recovery,
                           worker_launcher=fake_worker),
                host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
