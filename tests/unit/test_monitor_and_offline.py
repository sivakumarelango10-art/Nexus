"""Monitoring between the daily checks, and working on while the PC is offline."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from nexus.agents import workflows
from nexus.ai.models import AIRequest
from nexus.ai.router import AIRouter
from nexus.config import Settings
from nexus.core.policy.autonomy import AutonomyPolicy
from nexus.db.models import (
    AIUsage,
    Approval,
    Job,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.github.client import GitHubError
from nexus.orchestrator import conditions as cond
from nexus.orchestrator import monitor
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import Services, run_worker
from nexus.repair import service as repair_service
from nexus.workspace import clones
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_agent_repair_publishing import (
    APPROVE,
    GOOD,
    REAL_REPO,
    _patch_real_env,
    _real_settings,
    _seed_real_repo,
)
from tests.unit.test_agents import FakeServices, goal_row
from tests.unit.test_ai_router import GEM, GROQ, FakeAI, router
from tests.unit.test_repair import (
    BUGGY,
    FIXED,
    FakeRouter,
    reader_for,
    settings_for,
    writer_for,
)

NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)


def when(online: bool = True, mains: bool = True) -> Any:
    return lambda s: cond.evaluate(s, cond.Power(mains, 100 if mains else 10), online)


def add_repo(db: Database, name: str, scanned_h_ago: float | None,
             commit_h_ago: float = 100) -> int:
    with db.session() as s:
        row = Repository(
            id=int((s.scalar(select(func.max(Repository.id))) or 0) + 1),
            is_private=False, is_fork=False, is_archived=False, is_disabled=False,
            full_name=f"{OWNER}/{name}", name=name, owner=OWNER, visibility="public",
            html_url=f"https://github.com/{OWNER}/{name}", access_status="accessible",
            default_branch="main", last_commit_at=NOW - timedelta(hours=commit_h_ago),
            last_scanned_at=None if scanned_h_ago is None
            else NOW - timedelta(hours=scanned_h_ago))
        s.add(row)
        s.flush()
        return row.id


class Launcher:
    def __init__(self) -> None:
        self.started = 0

    def __call__(self, _s: Settings, _db: Database) -> int:
        self.started += 1
        return 4242


def tick(settings: Settings, db: Database, launch: Launcher, *, online: bool = True,
         mains: bool = True, now: datetime = NOW) -> dict[str, Any]:
    return monitor.tick(settings, db, launcher=launch, conditions=when(online, mains), now=now)


def finish_jobs(db: Database) -> None:
    with db.session() as s:
        for job in s.scalars(select(Job)):
            job.status, job.created_at = "succeeded", NOW


# ---------------------------------------------------------------------------- monitoring
def test_changed_repositories_first_then_the_one_scanned_longest_ago(tmp_path: Path,
                                                                     db: Database) -> None:
    settings, launch = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="a,b,c"), Launcher()
    add_repo(db, "a", 30)
    add_repo(db, "b", 10, commit_h_ago=1)
    add_repo(db, "c", 2)
    add_repo(db, "not-allowed", None)
    order = []
    for _ in range(3):
        res = tick(settings, db, launch)
        order.append(res.get("target", res["action"]))
        finish_jobs(db)
    assert order == [f"{OWNER}/b", f"{OWNER}/a", "up_to_date"]
    assert launch.started == 2


def test_it_stays_quiet_when_it_should(tmp_path: Path, db: Database) -> None:
    add_repo(db, "a", None)
    launch = Launcher()
    off = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="a", NEXUS_MONITOR_HOURS="0")
    assert tick(off, db, launch)["action"] == "disabled"
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="a", NEXUS_MONITOR_DAILY_SCANS="0")
    assert tick(settings, db, launch)["action"] == "daily_limit"
    assert tick(settings, db, launch, mains=False)["reason"] == "on_battery"
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    assert tick(settings, db, launch)["action"] == "stopped"
    assert launch.started == 0
    with db.session() as s:
        assert s.scalars(select(Job)).all() == []


def test_due_work_gets_a_worker_but_not_github_work_while_offline(tmp_path: Path,
                                                                  db: Database) -> None:
    settings, launch = settings_for(tmp_path), Launcher()
    JobQueue(db).enqueue("discover")
    late = datetime.now(UTC) + timedelta(minutes=1)
    assert tick(settings, db, launch, online=False, now=late)["action"] == "up_to_date"
    assert tick(settings, db, launch, now=late) == {"action": "resumed_queue", "jobs": 1,
                                                   "pid": 4242}


def test_a_finding_starts_one_repair_a_day_and_only_with_permission(tmp_path: Path,
                                                                    db: Database) -> None:
    settings, launch = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="a"), Launcher()
    now = datetime.now(UTC)
    repo_id = add_repo(db, "a", None)
    with db.session() as s:
        s.get_one(Repository, repo_id).last_scanned_at = now
        scan = RepositoryScan(repository_id=repo_id, status="succeeded", head_sha="h")
        s.add(scan)
        s.flush()
        s.add(ScanFinding(scan_id=scan.id, repository_id=repo_id, tool="ruff", rule="F401",
                          severity="low", confidence="confirmed", category="lint",
                          message="unused", fingerprint="f1"))
    assert tick(settings, db, launch, now=now)["action"] == "up_to_date"  # mode 2: analyse only
    AutonomyPolicy(settings, db).set_repository(f"{OWNER}/a", "owner", "assist",
                                                fields={"mode": 3})
    res = tick(settings, db, launch, now=now)
    assert res["action"] == "repair" and res["created"] is True
    finish_jobs(db)
    assert tick(settings, db, launch, now=now)["action"] == "up_to_date"


# ---------------------------------------------------------------------------- offline: worker
def test_offline_work_waits_without_spending_an_attempt(tmp_path: Path, db: Database,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="a")
    add_repo(db, "a", None)
    monkeypatch.setattr("nexus.orchestrator.conditions.internet_available",
                        lambda _s, _t=5.0: False)
    queue = JobQueue(db, settings=settings)
    queue.enqueue("discover")
    queue.enqueue("scan", f"{OWNER}/a")
    stats = asyncio.run(run_worker(settings, db, services=Services(settings, db)))
    assert stats["deferred"] == 2 and stats["failed"] == 0
    with db.session() as s:
        jobs = list(s.scalars(select(Job)))
        assert {j.status for j in jobs} == {"queued"} and {j.attempts for j in jobs} == {0}
        assert all((j.error or "").startswith("deferred: offline") for j in jobs)
        assert s.scalars(select(RepositoryScan)).all() == []


def _git(*args: str, cwd: Path) -> None:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True)  # noqa: S603 - fixed argv


def test_offline_uses_the_local_clone_but_a_github_failure_is_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"{OWNER}/a"
    target = clones.clone_dir(tmp_path, name)
    target.mkdir(parents=True)
    _git("init", "-q", cwd=target)
    (target / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git("add", ".", cwd=target)
    _git("commit", "-qm", "one", cwd=target)
    real = clones.git

    def no_fetch(*args: str, **kw: Any) -> str:
        if args[0] == "fetch":
            raise clones.CloneError("fatal: unable to access: Could not resolve host: github.com")
        return real(*args, **kw)

    monkeypatch.setattr(clones, "git", no_fetch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", "github_pat_" + "a" * 40)
    offline = clones.ensure_clone(tmp_path, name, "main", 1, 100, min_free_gb=0, retries=0,
                                  online=lambda: False)
    assert offline.action == "offline" and offline.head_sha == real("rev-parse", "HEAD",
                                                                    cwd=target)
    with pytest.raises(clones.CloneError, match="unable to access"):
        clones.ensure_clone(tmp_path, name, "main", 1, 100, min_free_gb=0, retries=0,
                            online=lambda: True)


# ---------------------------------------------------------------------------- offline: AI
class NoInternet(FakeAI):
    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host not in ("127.0.0.1", "localhost"):
            self.calls.append((request.url.host, request.url.path, {}))
            raise httpx.ConnectError("no route", request=request)
        return super().handler(request)


@pytest.mark.anyio
async def test_offline_uses_ollama_after_one_failed_cloud_call() -> None:
    fake = NoInternet()
    r = router(fake, [GEM, GROQ])
    probes: list[int] = []
    r._online = lambda: bool(probes.append(1))
    req = AIRequest("summary", "public text", complexity="medium", privacy="public")
    for _ in range(3):
        assert (await r.generate(req)).provider == "ollama"
    cloud = [h for h, _, _ in fake.calls if h not in ("127.0.0.1", "localhost")]
    assert len(cloud) == 1 and len(probes) == 1
    assert r.quota.breaker("org-1") == "closed"  # being offline is not the provider's outage


def test_a_new_worker_remembers_exhausted_credit(tmp_path: Path, db: Database) -> None:
    with db.session() as s:
        s.add(AIUsage(provider="groq", model="m", quota_group="org-1", task="t", ok=False,
                      status_code=402))
        s.add(AIUsage(provider="gemini", model="m", quota_group="proj-a", task="t", ok=False,
                      status_code=402, created_at=datetime.now(UTC) - timedelta(hours=2)))
    r = AIRouter(settings_for(tmp_path), db, slots=[GEM, GROQ], use_keyring=False)
    assert not r.usable(r.providers["groq"][0])
    assert r.usable(r.providers["gemini"][0])  # asked again after an hour


# ---------------------------------------------------------------------------- offline: push
class OfflineServices(FakeServices):
    async def writer(self) -> Any:
        raise GitHubError(0, "network error: ConnectError", "/user")


async def _offline_repair(tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
                          ) -> tuple[FakeRemote, Settings]:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist",
                                                fields={"mode": 3})
    goal, _ = workflows.start_goal(settings, db, "repair", REAL_REPO, requested_by="test")
    await workflows.build_runtime(settings, db, OfflineServices(FakeRouter([GOOD, APPROVE])),
                                  retry_base_s=0, poll_s=0.02, heartbeat_s=0.05).run()
    assert goal_row(db, goal).status == "succeeded"
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
    assert job.status == "proposed" and (job.error or "").startswith(repair_service.HELD_NOTE)
    assert remote.writes() == []
    return remote, settings


@pytest.mark.anyio
async def test_a_fix_made_offline_is_pushed_once_online(tmp_path: Path, db: Database,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    remote, settings = await _offline_repair(tmp_path, db, monkeypatch)
    launch = Launcher()
    assert tick(settings, db, launch, online=False, now=datetime.now(UTC))["action"] != \
        "publishing"
    finish_jobs(db)
    assert tick(settings, db, launch, now=datetime.now(UTC))["action"] == "publishing"

    still_offline = await repair_service.publish_held(
        settings, db, OfflineServices(FakeRouter([])))
    assert list(still_offline["published"].values()) == ["waiting"]
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        services = FakeServices(FakeRouter([]), w, r)
        done = await repair_service.publish_held(settings, db, services)
        assert list(done["published"].values()) == ["awaiting_approval"]
        writes = len(remote.writes())
        assert await repair_service.publish_held(settings, db, services) == {"published": {}}
    assert len(remote.writes()) == writes  # nothing is pushed twice
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert s.scalars(select(Approval)).one().kind == "open_pr"
    assert job.branch and remote.files_at(REAL_REPO, job.branch)["calc.py"] == FIXED
    assert remote.files_at(REAL_REPO, "main")["calc.py"] == BUGGY


@pytest.mark.anyio
async def test_a_fix_made_offline_is_dropped_when_the_branch_moved(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, settings = await _offline_repair(tmp_path, db, monkeypatch)
    repo = remote.repos[REAL_REPO]  # somebody pushed to main in the meantime
    repo.trees["t2"] = {"calc.py": BUGGY, "new.py": "y = 1\n"}
    repo.commits["c2"] = {"tree": "t2", "parents": [repo.refs["main"]]}
    repo.refs["main"] = "c2"
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        done = await repair_service.publish_held(settings, db,
                                                 FakeServices(FakeRouter([]), w, r))
    assert list(done["published"].values()) == ["failed"]
    assert remote.writes() == []
    with db.session() as s:
        assert "moved" in (s.scalars(select(RepairJob)).one().error or "")
        assert s.scalars(select(ScanFinding)).one().status == "open"
