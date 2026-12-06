"""Fleet scan state: every repository classified honestly, and only stale ones refreshed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from nexus.db.models import Repository, RepositoryScan
from nexus.db.session import Database
from nexus.intelligence.fleet import fleet_status
from nexus.orchestrator.queue import JobQueue

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
HEAD = "a" * 40


def add(db: Database, rid: int, name: str, scan: dict[str, Any] | None,
        head: str | None = HEAD) -> None:
    with db.session() as s:
        s.add(Repository(id=rid, full_name=f"o/{name}", name=name, owner="o",
                         html_url="https://x", visibility="private", is_private=True,
                         is_fork=False, is_archived=False, default_branch="main",
                         last_commit_sha=head))
        s.flush()
        if scan is not None:
            s.add(RepositoryScan(repository_id=rid, **{
                "status": "succeeded", "head_sha": HEAD,
                "finished_at": NOW - timedelta(hours=3), **scan}))


def test_every_state_is_distinguished(db: Database) -> None:
    complete = {"result": "clean", "coverage": 1.0, "confidence": "high"}
    add(db, 1, "fresh-clean", {"summary": complete})
    add(db, 2, "fresh-findings", {"summary": {**complete, "result": "findings"}})
    add(db, 3, "partial", {"status": "partial", "summary": {"result": "partial",
                                                             "coverage": 0.67,
                                                             "confidence": "medium"}})
    add(db, 4, "empty", {"status": "empty", "head_sha": None, "summary": {"result": "empty"}},
        head=None)
    add(db, 5, "failed", {"status": "failed", "error": "clone timed out", "summary": {}})
    add(db, 6, "legacy", {"summary": {"coverage": 1.0}})
    add(db, 7, "moved-on", {"summary": complete}, head="b" * 40)
    add(db, 8, "too-old", {"summary": complete, "finished_at": NOW - timedelta(days=9)})
    add(db, 9, "running", {"status": "running", "finished_at": None, "summary": {}})
    add(db, 10, "never", None)
    report = fleet_status(db, now=NOW)
    state = {r["repository"].split("/")[1]: r for r in report["repositories"]}
    assert {k: v["state"] for k, v in state.items()} == {
        "fresh-clean": "fresh", "fresh-findings": "fresh", "partial": "partial",
        "empty": "empty", "failed": "failed", "legacy": "legacy", "moved-on": "outdated",
        "too-old": "outdated", "running": "running", "never": "never"}
    assert state["legacy"]["coverage"] is None  # an unmeasured 100 % is not reported
    assert state["partial"]["reason"] == "coverage 67 %"
    assert state["failed"]["reason"] == "clone timed out"
    assert state["moved-on"]["behind_head"] is True
    assert report["fresh_results"] == {"clean": 1, "findings": 1}
    assert report["counts"]["outdated"] == 2 and report["total"] == 10
    assert sorted(report["refresh"]) == sorted(
        f"o/{n}" for n in ("partial", "failed", "legacy", "moved-on", "too-old", "never"))


def test_refresh_queues_each_stale_repository_once(db: Database) -> None:
    add(db, 1, "legacy", {"summary": {}})
    add(db, 2, "never", None)
    queue = JobQueue(db)
    report = fleet_status(db, now=NOW)
    first = [queue.enqueue("scan", n, priority=80) for n in report["refresh"]]
    second = [queue.enqueue("scan", n, priority=80) for n in report["refresh"]]
    assert all(first) and second == [None, None]
