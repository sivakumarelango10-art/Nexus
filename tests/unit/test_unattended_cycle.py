"""Unattended-cycle defects found in the first real scheduled run (2026-12-07 08:34 local).

Docker Desktop was not running, so 26 of the 34 fleet rescans were recorded as *failed scans*
inside *succeeded jobs*, and the cycle reported "39 succeeded, 0 failed". These tests pin the
fixed behaviour: the cycle starts Docker when allowed, scans that cannot run are postponed
without spending an attempt or writing a scan record, and the cycle summary says what happened.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from nexus.config import Settings
from nexus.creator.service import CreatorError, normalise_name, score_idea
from nexus.db.models import CycleRun, Job, Notification, RepositoryScan
from nexus.db.session import Database
from nexus.execution.docker_host import DockerStatus, docker_desktop_candidates, ensure_docker
from nexus.orchestrator import cycle as cycle_mod
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import Services, h_scan, run_worker
from tests.unit.test_repair import settings_for

OWNER = "sivakumarelango10-art"
REAL_PREFLIGHT = cycle_mod._docker_preflight  # noqa: SLF001 - conftest stubs it per test
REAL_HOUSEKEEPING = cycle_mod._cache_housekeeping  # noqa: SLF001 - likewise


class FakeBox:
    """A DockerSandbox stand-in whose engine comes up after `up_after` checks."""

    def __init__(self, up_after: int | None) -> None:
        self.up_after, self.checks = up_after, 0

    def available(self) -> bool:
        self.checks += 1
        return self.up_after is not None and self.checks > self.up_after


def desktop_env(tmp_path: Path) -> dict[str, str]:
    exe = tmp_path / "Programs" / "DockerDesktop" / "Docker Desktop.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return {"LOCALAPPDATA": str(tmp_path)}


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


# ---------------------------------------------------------------- Docker preflight

def test_reachable_engine_is_left_alone(tmp_path: Path) -> None:
    launched: list[Path] = []
    status = ensure_docker(settings_for(tmp_path), sandbox=FakeBox(0),  # type: ignore[arg-type]
                           env=desktop_env(tmp_path), launcher=launched.append)
    assert status.available and not status.started and launched == []


def test_autostart_off_never_launches(tmp_path: Path) -> None:
    launched: list[Path] = []
    status = ensure_docker(settings_for(tmp_path, NEXUS_DOCKER_AUTOSTART="false"),
                           sandbox=FakeBox(None), env=desktop_env(tmp_path),  # type: ignore[arg-type]
                           launcher=launched.append)
    assert not status.available and launched == [] and "autostart is off" in status.detail


def test_down_engine_is_started_and_waited_for(tmp_path: Path) -> None:
    launched: list[Path] = []
    clock = Clock()
    status = ensure_docker(settings_for(tmp_path), sandbox=FakeBox(3),  # type: ignore[arg-type]
                           env=desktop_env(tmp_path), launcher=launched.append,
                           sleep=clock.sleep, clock=clock)
    assert status == DockerStatus(True, started=True, waited_s=15.0,
                                  detail="started Docker Desktop")
    assert [p.name for p in launched] == ["Docker Desktop.exe"]


def test_engine_that_never_comes_up_is_reported_with_the_wait(tmp_path: Path) -> None:
    clock = Clock()
    status = ensure_docker(settings_for(tmp_path, NEXUS_DOCKER_START_WAIT_S="30"),
                           sandbox=FakeBox(None), env=desktop_env(tmp_path),  # type: ignore[arg-type]
                           launcher=lambda _p: None, sleep=clock.sleep, clock=clock)
    assert not status.available and status.started and status.waited_s == 30.0
    assert "not ready after 30 s" in status.detail


def test_missing_docker_desktop_and_launch_errors_are_reported(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    missing = ensure_docker(settings, sandbox=FakeBox(None),  # type: ignore[arg-type]
                            env={"LOCALAPPDATA": str(tmp_path / "none")})
    assert not missing.available and "was not found" in missing.detail

    def refuse(_p: Path) -> None:
        raise OSError("access denied")

    refused = ensure_docker(settings, sandbox=FakeBox(None), env=desktop_env(tmp_path),  # type: ignore[arg-type]
                            launcher=refuse)
    assert not refused.available and "access denied" in refused.detail


def test_docker_desktop_install_locations() -> None:
    paths = docker_desktop_candidates({"LOCALAPPDATA": "C:/u", "ProgramFiles": "C:/pf"})
    assert [p.as_posix() for p in paths] == [
        "C:/u/Programs/DockerDesktop/Docker Desktop.exe",
        "C:/pf/Docker/Docker/Docker Desktop.exe"]


# ---------------------------------------------------------------- worker deferral

def _db(tmp_path: Path) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    return settings, db


class DockerDown(Services):
    def docker_ok(self, *, refresh: bool = False) -> bool:
        return False


@pytest.mark.anyio
async def test_scan_is_postponed_while_docker_is_down(tmp_path: Path) -> None:
    settings, db = _db(tmp_path)
    queue = JobQueue(db)
    job_id = queue.enqueue("scan", f"{OWNER}/demo")
    assert job_id is not None
    stats = await run_worker(settings, db, handlers={"scan": h_scan},
                             services=DockerDown(settings, db))
    assert stats["deferred"] == 1 and stats["succeeded"] == 0 and stats["failed"] == 0
    with db.session() as s:
        job = s.get(Job, job_id)
        assert job is not None
        assert job.status == "queued" and job.attempts == 0  # no attempt spent
        assert job.error and job.error.startswith("deferred: Docker is not available")
        run_after = job.run_after if job.run_after.tzinfo else job.run_after.replace(tzinfo=UTC)
        assert run_after > datetime.now(UTC)
        # no scan record for a scan that never ran: the fleet keeps the previous result
        assert list(s.scalars(select(RepositoryScan))) == []
    # still deferred on the next run, and nothing is claimed twice in one run
    again = await run_worker(settings, db, handlers={"scan": h_scan},
                             services=DockerDown(settings, db))
    assert again.get("deferred", 0) == 0  # not due yet


@pytest.mark.anyio
async def test_scan_outcomes_are_counted_separately_from_job_outcomes(tmp_path: Path) -> None:
    settings, db = _db(tmp_path)
    queue = JobQueue(db)
    for name in ("a", "b", "c"):
        queue.enqueue("scan", f"{OWNER}/{name}")
    results = iter([{"status": "succeeded"}, {"status": "failed"}, {"status": "partial"}])

    async def scan(_sv: Services, _job: Any) -> dict[str, Any]:
        return next(results)

    stats = await run_worker(settings, db, handlers={"scan": scan},
                             services=Services(settings, db))
    assert stats["succeeded"] == 3
    assert (stats["scans_succeeded"], stats["scans_failed"], stats["scans_partial"]) == (1, 1, 1)


@pytest.mark.anyio
async def test_max_jobs_counts_jobs_not_scan_outcomes(tmp_path: Path) -> None:
    settings, db = _db(tmp_path)
    queue = JobQueue(db)
    for name in ("a", "b", "c"):
        queue.enqueue("scan", f"{OWNER}/{name}")

    async def scan(_sv: Services, _job: Any) -> dict[str, Any]:
        return {"status": "succeeded"}

    stats = await run_worker(settings, db, max_jobs=2, handlers={"scan": scan},
                             services=Services(settings, db))
    assert stats["succeeded"] == 2


@pytest.mark.anyio
async def test_h_scan_returns_redacted_error_and_planner_runs_agents_without_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """h_scan exposes failure reason on Job result; plan_daily_cycle runs agents in the cycle."""
    from types import SimpleNamespace

    from nexus.core.policy import AutonomyPolicy
    from nexus.db.models import Repository
    from nexus.intelligence import scan_service
    from nexus.orchestrator.worker import Services, plan_daily_cycle

    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST="restaurant",
        NEXUS_AUTO_CREATE_PROJECTS="false",
    )
    db = Database(settings.database_url)
    db.create_all()
    with db.session() as s:
        s.add(
            Repository(
                id=77,
                full_name=f"{OWNER}/restaurant",
                name="restaurant",
                owner=OWNER,
                html_url=f"https://github.com/{OWNER}/restaurant",
                visibility="private",
                is_private=True,
                is_fork=False,
                is_archived=False,
                default_branch="main",
                access_status="accessible",
            )
        )
    pol_mgr = AutonomyPolicy(settings, db)
    pol_mgr.set_global("owner", "enable repair cycle", mode=3)
    pol_mgr.set_repository(f"{OWNER}/restaurant", "owner", "enable repair", fields={"mode": 3})

    monkeypatch.setattr(
        scan_service,
        "scan_repository",
        lambda *_a, **_k: SimpleNamespace(
            scan_id=1,
            status="failed",
            result="failed",
            health_score=None,
            coverage=0.0,
            confidence="none",
            error="clone failed: missing token",
        ),
    )

    class _DockerUp(Services):
        def docker_ok(self, *, refresh: bool = False) -> bool:
            return True

    enqueued = plan_daily_cycle(settings, db)
    assert len(enqueued) >= 3  # discover + scan + agents
    seen_kinds: list[str] = []

    async def fake_ok(_sv: Services, job: Any) -> dict[str, Any]:
        seen_kinds.append(job.kind)
        if job.kind == "scan":
            return await h_scan(_sv, job)
        return {"ok": True}

    stats = await run_worker(
        settings,
        db,
        handlers={
            "discover": fake_ok,
            "scan": fake_ok,
            "agents": fake_ok,
            "merge_pending": fake_ok,
        },
        services=_DockerUp(settings, db),
    )
    assert seen_kinds == ["discover", "scan", "agents", "merge_pending"]
    assert stats["scans_failed"] == 1
    with db.session() as s:
        scan_job = s.scalars(select(Job).where(Job.kind == "scan")).one()
        assert scan_job.result is not None
        assert "missing token" in str(scan_job.result.get("error") or "")


# ---------------------------------------------------------------- cycle reporting

def _run(settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch,
         stats: dict[str, int], docker: dict[str, Any] | None = None) -> int:
    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        return stats

    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle", lambda *_a: [1])
    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)
    if docker is not None:
        monkeypatch.setattr("nexus.execution.docker_host.ensure_docker",
                            lambda _s: DockerStatus(**docker))
        monkeypatch.setattr(cycle_mod, "_docker_preflight", REAL_PREFLIGHT)
    return asyncio.run(cycle_mod.run_cycle(settings, db, trigger="scheduled"))


def _titles(db: Database) -> list[str]:
    with db.session() as s:
        return [n.title for n in s.scalars(select(Notification).order_by(Notification.id))]


def test_docker_down_cycle_postpones_and_says_so(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _db(tmp_path)
    code = _run(settings, db, monkeypatch,
                {"succeeded": 3, "failed": 0, "retried": 0, "stopped": 0, "deferred": 26},
                docker={"available": False, "started": True, "waited_s": 240.0,
                        "detail": "started Docker Desktop but the engine was not ready"})
    assert code == 2
    with db.session() as s:
        (run,) = s.scalars(select(CycleRun))
        assert run.status == "succeeded"
        assert run.summary["docker"]["available"] is False
        assert run.summary["jobs"]["deferred"] == 26
    titles = _titles(db)
    assert "Docker is not running: scans postponed" in titles
    assert "Nightly cycle finished with 26 job(s) postponed" in titles
    assert "Nightly cycle completed" not in titles


def test_failed_scans_inside_succeeded_jobs_are_not_reported_as_success(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _db(tmp_path)
    code = _run(settings, db, monkeypatch,
                {"succeeded": 5, "failed": 0, "retried": 0, "stopped": 0,
                 "scans_succeeded": 3, "scans_failed": 2})
    assert code == 0  # the jobs ran; the scans' own failures are reported, not hidden
    titles = _titles(db)
    assert "Nightly cycle finished: 2 scan(s) failed" in titles
    assert "Nightly cycle completed" not in titles
    with db.session() as s:
        done = s.scalars(select(Notification).where(
            Notification.category == "cycle_completed")).one()
        assert "Scans: 2 failed, 3 succeeded." in done.message


def test_cache_size_cap_is_enforced_after_the_worker_when_docker_is_up(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _db(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(cycle_mod, "_cache_housekeeping",
                        lambda _s, _db: calls.append("prune") or {"wiped": ["npm"]})
    _run(settings, db, monkeypatch, {"succeeded": 1, "failed": 0})
    assert calls == ["prune"]
    with db.session() as s:
        (run,) = s.scalars(select(CycleRun))
        assert run.summary["dep_cache"] == {"wiped": ["npm"]}

    calls.clear()  # Docker down: nothing to prune, and nothing is attempted
    _run(settings, db, monkeypatch, {"succeeded": 0, "failed": 0, "deferred": 2},
         docker={"available": False, "started": False, "waited_s": 0.0, "detail": "down"})
    assert calls == []


def test_cache_housekeeping_never_raises_and_respects_the_switch(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _db(tmp_path)

    def boom(_self: object) -> dict[str, Any]:
        raise RuntimeError("docker volume inspect hung")

    monkeypatch.setattr("nexus.execution.depcache.DependencyCache.enforce_limit", boom)
    assert REAL_HOUSEKEEPING(settings, db) == {
        "error": "RuntimeError: docker volume inspect hung"}
    assert "skipped" in REAL_HOUSEKEEPING(dataclasses.replace(settings, dep_cache=False), db)


# ---------------------------------------------------------------- creator names

@pytest.mark.parametrize("raw,expected", [
    ("api\u2011watchdog", "api-watchdog"),  # non-breaking hyphen, seen in the real cycle
    ("collab\u2013canvas", "collab-canvas"),  # en dash
    ("policy—genie", "policy-genie"),  # em dash
])
def test_typographic_dashes_in_project_names_are_normalised(raw: str, expected: str) -> None:
    assert normalise_name(raw) == expected
    idea = score_idea({"name": raw, "problem": "p", "features": ["a", "b"]}, [])
    assert idea.idea.name == expected


@pytest.mark.parametrize("raw", ["../etc", "naïve-tool", "a", "x--y", "bad/name", "Policy Genie",
                                 "ai_scribe", "x‑‑y"])
def test_names_that_are_still_invalid_are_rejected(raw: str) -> None:
    with pytest.raises(CreatorError):
        score_idea({"name": raw}, [])
