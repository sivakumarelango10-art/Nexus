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
    Job,
    ProjectIdea,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database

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
            scan = RepositoryScan(repository_id=repo.id, status="succeeded", head_sha="a" * 40,
                                  health_score=health, summary={"coverage": 1.0},
                                  finished_at=now)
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
        audit.append(s, "e2e", "seeded", None, {"repos": len(REPOS)})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()
    data_dir = Path(args.data_dir or tempfile.mkdtemp(prefix="nexus-e2e-"))
    settings = Settings.load(env={"NEXUS_DATA_DIR": str(data_dir), "NEXUS_GITHUB_OWNER": OWNER,
                                  "OLLAMA_BASE_URL": "http://127.0.0.1:9",
                                  "NEXUS_API_TOKEN": E2E_TOKEN},
                             root=data_dir)
    db = Database(settings.database_url)
    db.create_all()
    seed(settings, db)
    uvicorn.run(create_app(settings, db), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
