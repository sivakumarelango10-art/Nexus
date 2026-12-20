from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nexus.core.policy import PolicyViolation
from nexus.db.models import AgentGoal, Job, Repository
from nexus.db.session import Database
from nexus.orchestrator.queue import ClaimedJob, JobQueue
from nexus.orchestrator.worker import Services, plan_daily_cycle, run_worker
from tests.conftest import OWNER
from tests.unit.test_repair import settings_for

pytestmark = pytest.mark.anyio


def test_enqueue_dedupes_and_claim_is_exclusive_per_target(db: Database) -> None:
    q = JobQueue(db)
    a = q.enqueue("scan", "o/a", priority=10)
    assert q.enqueue("scan", "o/a") is None  # duplicate active job
    q.enqueue("repair", "o/a", priority=60)
    b = q.enqueue("scan", "o/b", priority=200)
    first = q.claim("w1")
    assert a is not None and first is not None and first.id == a and first.attempts == 1
    second = q.claim("w2")  # repair o/a is blocked while scan o/a runs
    assert second is not None and second.id == b
    assert q.claim("w3") is None
    q.complete(a, {"ok": True})
    third = q.claim("w3")
    assert third is not None and third.kind == "repair"


def test_expired_lease_is_recovered_and_retry_backs_off(db: Database) -> None:
    q = JobQueue(db, lease_s=60)
    jid = q.enqueue("scan", "o/a", max_attempts=2)
    assert jid is not None
    assert q.claim() is not None
    with db.session() as s:
        job = s.get(Job, jid)
        assert job is not None
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert q.recover_expired() == 1
    claimed = q.claim()
    assert claimed is not None and claimed.attempts == 2
    assert q.fail(jid, "boom") == "failed"  # attempts exhausted
    j2 = q.enqueue("scan", "o/b")
    assert j2 is not None and q.claim() is not None
    assert q.fail(j2, "transient") == "queued"
    assert q.claim() is None  # backoff: not runnable yet


async def test_worker_runs_handlers_and_honours_stop(tmp_path: Path, db: Database) -> None:
    settings = settings_for(tmp_path)
    q = JobQueue(db)
    seen: list[str] = []

    async def ok(_sv: Services, job: ClaimedJob) -> dict[str, Any]:
        seen.append(f"{job.kind}:{job.target}")
        return {"ok": True}

    async def denied(_sv: Services, _job: ClaimedJob) -> dict[str, Any]:
        raise PolicyViolation("not allowed")

    q.enqueue("scan", "o/a")
    q.enqueue("repair", "o/x", priority=200)
    sv = Services(settings, db)
    stats = await run_worker(settings, db, handlers={"scan": ok, "repair": denied}, services=sv)
    assert seen == ["scan:o/a"]
    assert stats["succeeded"] == 1 and stats["failed"] == 1  # policy errors never retry
    q.enqueue("scan", "o/c")
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    stats = await run_worker(settings, db, handlers={"scan": ok}, services=sv)
    assert stats["stopped"] == 1 and seen == ["scan:o/a"]
    assert q.counts()["queued"] == 1


def test_daily_cycle_plan(tmp_path: Path, db: Database) -> None:
    settings = settings_for(tmp_path, NEXUS_DAILY_SCAN_LIMIT="2",
                            NEXUS_FIXTURE_MODE_ENABLED="true")
    with db.session() as s:
        for i, name in enumerate(["nexus-sandbox-fixture", "alpha", "beta", "gamma"], start=1):
            s.add(Repository(id=i, full_name=f"{OWNER}/{name}", name=name, owner=OWNER,
                             html_url="x", visibility="private", is_private=True, is_fork=False,
                             is_archived=False, default_branch="main"))
    ids = plan_daily_cycle(settings, db)
    with db.session() as s:
        jobs = [(j.kind, j.target) for j in s.query(Job).filter(Job.id.in_(ids))]
    kinds = [k for k, _ in jobs]
    assert kinds.count("discover") == 1 and kinds.count("scan") == 2
    assert ("scan", f"{OWNER}/nexus-sandbox-fixture") in jobs  # write-scope repos first
    with db.session() as s:  # repairs are agent goals, run by one `agents` job
        goals = [(g.kind, g.target) for g in s.query(AgentGoal)]
    assert goals == [("repair", f"{OWNER}/nexus-sandbox-fixture")]
    assert kinds.count("agents") == 1 and "repair" not in kinds
    assert "create_project" in kinds and "merge_pending" in kinds
    assert plan_daily_cycle(settings, db) == []  # idempotent while jobs are active
