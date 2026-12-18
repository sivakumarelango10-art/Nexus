"""Regression tests for cancellation, Docker cleanup, recovery, STOP, and scan scope."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus import audit, cli
from nexus.agents import workflows
from nexus.core.policy import PolicyViolation, WritePolicy, is_scan_allowed, scan_scope
from nexus.db.models import AuditLog, Job, Repository, RepositoryScan
from nexus.db.session import Database
from nexus.execution import process as proc_mod
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import DockerSandbox, StepResult
from nexus.intelligence import scan_service
from nexus.intelligence.scanners import ScanStep
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import Services, plan_daily_cycle, run_worker
from tests.conftest import OWNER
from tests.unit.test_repair import settings_for

AUTH_ALLOWLIST = "restaurant,storeside,safeguard"
TEN_ONE_TIME = (
    "jessie",
    "mindvault-cli",
    "mystoreside",
    "qraftly",
    "sincommunity",
    "sivakumarelango10-6288s-projects-agent",
    "smart-travel",
    "teamsinc",
    "theervu-ai",
    "zyrocore",
)


def _seed_repos(db: Database, names: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    with db.session() as s:
        for i, name in enumerate(names, start=1):
            full = f"{OWNER}/{name}"
            s.add(Repository(
                id=i, full_name=full, name=name, owner=OWNER, html_url="https://x",
                visibility="private", is_private=True, is_fork=False, is_archived=False,
                default_branch="main", size_kb=64,
            ))
            out[full] = i
    return out


# ------------------------------------------------------------------ 1. Subprocess cancellation
def test_subprocess_run_aborts_promptly_on_cancel_event() -> None:
    ev = threading.Event()
    timer = threading.Timer(0.25, ev.set)
    timer.start()
    t0 = time.monotonic()
    try:
        res = proc_mod.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_s=30,
            cancel_event=ev,
            poll_s=0.05,
        )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert res.cancelled is True and res.timed_out is False and res.ok is False
    assert elapsed < 5.0


def test_subprocess_run_returns_immediately_if_already_cancelled() -> None:
    ev = threading.Event()
    ev.set()
    res = proc_mod.run([sys.executable, "-c", "print('should not run')"], cancel_event=ev)
    assert res.cancelled is True and res.stdout == "" and not res.ok


# ------------------------------------------------------------------ 2. Docker cleanup & 3. SIGINT
def test_docker_step_labels_and_cleanup_on_cancel_sigint_and_created_timeout(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    mode = "cancel"

    def runner(args: list[str], **_kw: Any) -> ProcessResult:
        calls.append(list(args))
        cmd = args[1] if len(args) > 1 else ""
        if cmd == "run":
            if mode == "cancel":
                return ProcessResult(tuple(args), -1, "", "cancelled", cancelled=True)
            if mode == "sigint":
                return ProcessResult(tuple(args), 130, "", "SIGINT")
            if mode == "created_timeout":
                return ProcessResult(tuple(args), -1, "", "", timed_out=True)
        if cmd == "kill" and mode == "created_timeout":
            return ProcessResult(tuple(args), 1, "", "container is not running")
        return ProcessResult(tuple(args), 0, "", "")

    box = DockerSandbox(runner=runner)

    res_cancel = box.run_step("nexus-work-1", "ruff:.", "img", "ruff check", network=False)
    run_args = next(c for c in calls if c[1] == "run")
    assert "nexus=1" in run_args and "nexus.volume=nexus-work-1" in run_args
    assert res_cancel.cancelled is True and not res_cancel.ok
    assert [c[1] for c in calls[-2:]] == ["kill", "rm"] and "-f" in calls[-1]
    assert box.active_containers() == set()

    calls.clear()
    mode = "sigint"
    res_sigint = box.run_step("nexus-work-1", "bandit:.", "img", "bandit", network=False)
    assert res_sigint.cancelled is True and res_sigint.exit_code == 130
    assert [c[1] for c in calls[-2:]] == ["kill", "rm"]

    calls.clear()
    mode = "created_timeout"
    res_timeout = box.run_step("nexus-work-1", "pytest:.", "img", "pytest", network=False)
    assert res_timeout.timed_out is True
    assert [c[1] for c in calls[-2:]] == ["kill", "rm"]

    # Prepare failure / interrupt must also destroy volume and clean container
    calls.clear()
    mode = "sigint"
    with pytest.raises(Exception, match="prepare cancelled"):
        box.prepare(tmp_path, "img")
    assert any(c[1:3] == ["volume", "rm"] for c in calls)
    assert any(c[1] == "rm" and "-f" in c for c in calls)


def test_docker_orphan_cleanup_protects_running_and_cache_volumes() -> None:
    calls: list[list[str]] = []

    def runner(args: list[str], **_kw: Any) -> ProcessResult:
        calls.append(list(args))
        if args[1] == "ps":
            if "label=nexus=1" in args:
                out = "c1\tnexus-step-dead\tCreated\nc2\tnexus-step-live\tUp 2 minutes\n"
            elif "name=nexus-step-" in args:
                out = "c3\tnexus-step-legacy\tCreated\n"
            else:
                out = ""
            return ProcessResult(tuple(args), 0, out, "")
        if args[1:3] == ["volume", "ls"]:
            return ProcessResult(
                tuple(args), 0,
                "nexus-work-orphan\nnexus-work-protected\nnexus-cache-npm-v1\n", "",
            )
        return ProcessResult(tuple(args), 0, "", "")

    cleaned = DockerSandbox(runner=runner).cleanup_orphans(
        protected_volumes={"nexus-work-protected"},
    )
    assert cleaned["containers"] == ["nexus-step-dead", "nexus-step-legacy"]
    assert cleaned["volumes"] == ["nexus-work-orphan"]
    assert not any("c2" in c or "nexus-work-protected" in c or "nexus-cache" in c for c in calls)


def test_sigint_step_aborts_analyze_tree_without_running_remaining_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    _seed_repos(db, ["restaurant"])
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="abc", path=tmp_path))
    steps = [ScanStep("ruff:.", "img", "true", network=False),
             ScanStep("bandit:.", "img", "true", network=False)]
    monkeypatch.setattr(scan_service, "plan_steps", lambda *_a, **_k: steps)
    ran: list[str] = []
    destroyed: list[str] = []

    class FakeSession:
        def step(self, name: str, *_a: Any, **_k: Any) -> StepResult:
            ran.append(name)
            return StepResult(name, 130, "", "SIGINT", False, 0.2, False, cancelled=False)

    class FakeBox:
        def available(self) -> bool:
            return True

        def session(self, *_a: Any, **_k: Any) -> Any:
            class _Ctx:
                def __enter__(self) -> FakeSession:
                    return FakeSession()

                def __exit__(self, *_exc: object) -> None:
                    destroyed.append("vol")

            return _Ctx()

    report = scan_service.scan_repository(
        settings, db, f"{OWNER}/restaurant", sandbox=FakeBox(),  # type: ignore[arg-type]
    )
    assert ran == ["ruff:."]
    assert destroyed == ["vol"]
    assert report.status == "cancelled"


# ------------------------------------------------------------------ 4. Worker shutdown & 5. STOP
@pytest.mark.anyio
async def test_worker_shutdown_cancels_blocking_scan_without_hanging(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST=AUTH_ALLOWLIST)
    _seed_repos(db, ["restaurant"])
    queue = JobQueue(db, settings=settings)
    job_id = queue.enqueue("scan", f"{OWNER}/restaurant")
    assert job_id is not None

    started = threading.Event()
    saw_cancel = threading.Event()

    def slow_scan(_settings: Any, _db: Database, _target: str, *,
                  cancel_event: threading.Event | None = None, **_kw: Any) -> Any:
        started.set()
        assert cancel_event is not None
        if cancel_event.wait(timeout=10.0):
            saw_cancel.set()
        return SimpleNamespace(
            scan_id=1, full_name=f"{OWNER}/restaurant", status="cancelled",
            head_sha=None, health_score=None, counts={}, steps=[],
            coverage=0.0, error="cancelled", result="cancelled", confidence="none",
        )

    monkeypatch.setattr("nexus.intelligence.scan_service.scan_repository", slow_scan)

    class UpServices(Services):
        def docker_ok(self, *, refresh: bool = False) -> bool:
            return True

    task = asyncio.create_task(run_worker(settings, db, services=UpServices(settings, db)))
    deadline = time.monotonic() + 5.0
    while not started.is_set():
        if task.done():
            await task
            raise AssertionError("worker finished before slow_scan started")
        assert time.monotonic() < deadline, "timed out waiting for slow_scan to start"
        await asyncio.sleep(0.02)
    t0 = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)
    assert (time.monotonic() - t0) < 5.0
    assert saw_cancel.is_set()
    with db.session() as s:
        job = s.get(Job, job_id)
        assert job is not None and job.status == "queued" and job.lease_owner is None
        assert job.attempts == 0
        actions = [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]
        assert "worker.finished" in actions and audit.verify(s).ok


@pytest.mark.anyio
async def test_worker_handles_keyboard_interrupt_without_leaving_running_job(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST=AUTH_ALLOWLIST)
    _seed_repos(db, ["storeside"])
    queue = JobQueue(db, settings=settings)
    job_id = queue.enqueue("scan", f"{OWNER}/storeside")
    assert job_id is not None

    def sigint_scan(*_a: Any, **_kw: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr("nexus.intelligence.scan_service.scan_repository", sigint_scan)

    class UpServices(Services):
        def docker_ok(self, *, refresh: bool = False) -> bool:
            return True

    with pytest.raises(KeyboardInterrupt):
        await run_worker(settings, db, services=UpServices(settings, db))
    with db.session() as s:
        job = s.get(Job, job_id)
        assert job is not None and job.status == "queued" and job.lease_owner is None
        assert job.attempts == 0
        assert audit.verify(s).ok


@pytest.mark.anyio
async def test_stop_file_prevents_recovery_and_aborts_active_scan(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST=AUTH_ALLOWLIST)
    _seed_repos(db, ["restaurant"])
    queue = JobQueue(db)
    stale_id = queue.enqueue("scan", f"{OWNER}/restaurant")
    assert stale_id is not None
    with db.session() as s:
        stale = s.get(Job, stale_id)
        assert stale is not None
        stale.status = "running"
        stale.lease_owner = "HOST:999999"
        stale.lease_expires_at = datetime.now(UTC) - timedelta(minutes=5)

    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stopped\n", encoding="utf-8")
    stats = await run_worker(settings, db, services=Services(settings, db))
    assert stats["stopped"] == 1
    with db.session() as s:
        stale = s.get(Job, stale_id)
        assert stale is not None and stale.status == "running"  # STOP skipped recovery mutations

    # Now start fresh without STOP, trigger STOP while scan runs actively -> aborted promptly
    settings.stop_file.unlink()
    with db.session() as s:
        stale = s.get(Job, stale_id)
        assert stale is not None
        stale.status, stale.lease_owner, stale.lease_expires_at = "queued", None, None

    started = threading.Event()

    def scan_watching_cancel(_settings: Any, _db: Database, target: str, *,
                             cancel_event: threading.Event | None = None,
                             should_cancel: Any = None, **_kw: Any) -> Any:
        started.set()
        assert cancel_event is not None
        for _ in range(100):
            if cancel_event.is_set() or (should_cancel and should_cancel()):
                return SimpleNamespace(
                    scan_id=2, full_name=target, status="cancelled",
                    head_sha=None, health_score=None, counts={}, steps=[],
                    coverage=0.0, error="emergency stop", result="cancelled", confidence="none",
                )
            time.sleep(0.05)
        raise AssertionError("active scan did not observe STOP cancellation")

    monkeypatch.setattr("nexus.intelligence.scan_service.scan_repository", scan_watching_cancel)

    class UpServices(Services):
        def docker_ok(self, *, refresh: bool = False) -> bool:
            return True

    worker_task = asyncio.create_task(run_worker(settings, db, services=UpServices(settings, db)))
    deadline = time.monotonic() + 5.0
    while not started.is_set():
        if worker_task.done():
            res = await worker_task
            raise AssertionError(f"worker finished before scan started: {res}")
        assert time.monotonic() < deadline, "timed out waiting for scan_watching_cancel"
        await asyncio.sleep(0.02)
    settings.stop_file.write_text("stopped\n", encoding="utf-8")
    done_stats = await asyncio.wait_for(worker_task, timeout=8.0)
    assert done_stats["cancelled"] == 1 and done_stats["stopped"] == 1
    with db.session() as s:
        job = s.get(Job, stale_id)
        assert job is not None and job.status == "cancelled"


# ------------------------------------------------------------------ 6. Stale job reconciliation
def test_reconcile_stalled_jobs_finalizes_completed_scans_and_detects_dead_pid(
    db: Database,
) -> None:
    repo_ids = _seed_repos(db, ["Nexus", "Typing-Agent", "restaurant"])
    q = JobQueue(db)
    j_done = q.enqueue("scan", f"{OWNER}/Nexus", priority=80)
    j_dead = q.enqueue("scan", f"{OWNER}/Typing-Agent", priority=80)
    j_incomplete = q.enqueue("scan", f"{OWNER}/restaurant", priority=80)
    assert j_done and j_dead and j_incomplete

    with db.session() as s:
        now = datetime.now(UTC)
        # Job with expired lease + completed partial scan (#192 pattern)
        row_done = s.get(Job, j_done)
        assert row_done is not None
        row_done.status = "running"
        row_done.attempts = 1
        row_done.lease_owner = "TESTHOST:28340"
        row_done.lease_expires_at = now - timedelta(minutes=10)
        s.add(RepositoryScan(
            id=192, repository_id=repo_ids[f"{OWNER}/Nexus"], status="partial",
            started_at=now, finished_at=now + timedelta(seconds=120), health_score=88,
            summary={"result": "partial", "coverage": 0.88, "confidence": "medium"},
        ))

        # Job with unexpired lease whose local PID exited + completed scan (#195 pattern)
        row_dead = s.get(Job, j_dead)
        assert row_dead is not None
        row_dead.status = "running"
        row_dead.attempts = 1
        row_dead.lease_owner = "TESTHOST:12460"
        row_dead.lease_expires_at = now + timedelta(minutes=50)
        s.add(RepositoryScan(
            id=195, repository_id=repo_ids[f"{OWNER}/Typing-Agent"], status="partial",
            started_at=now, finished_at=now + timedelta(seconds=600), health_score=75,
            summary={"result": "partial", "coverage": 0.75, "confidence": "medium"},
        ))

        # Truly interrupted job (no finished scan)
        row_inc = s.get(Job, j_incomplete)
        assert row_inc is not None
        row_inc.status = "running"
        row_inc.attempts = 1
        row_inc.lease_owner = "TESTHOST:33333"
        row_inc.lease_expires_at = now + timedelta(minutes=50)

    summary = q.reconcile_stalled_jobs(host="TESTHOST", alive=lambda _pid: False, actor="recovery")
    assert summary == {"reconciled": [j_done, j_dead], "requeued": [j_incomplete]}
    with db.session() as s:
        a = s.get(Job, j_done)
        b = s.get(Job, j_dead)
        c = s.get(Job, j_incomplete)
        assert a is not None and a.status == "succeeded" and a.lease_owner is None
        assert a.result["reconciled_scan_id"] == 192 and a.result["health"] == 88
        assert b is not None and b.status == "succeeded" and b.result["reconciled_scan_id"] == 195
        assert c is not None and c.status == "queued" and c.lease_owner is None
        assert audit.verify(s).ok


# ------------------------------------------------------------------ 7. One-time auth & Scope/STOP
@pytest.mark.anyio
async def test_one_time_authorization_allows_existing_jobs_only_once(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST=AUTH_ALLOWLIST)
    _seed_repos(db, [*TEN_ONE_TIME, "restaurant", "Nexus"])
    raw_q = JobQueue(db)  # simulating legacy pre-existing rows created before scope enforcement
    one_time_id = raw_q.enqueue("scan", f"{OWNER}/jessie", priority=80)
    unauth_id = raw_q.enqueue("scan", f"{OWNER}/Nexus", priority=80)
    assert one_time_id is not None and unauth_id is not None

    granted = raw_q.authorize_one_time_scans([one_time_id], actor="recovery",
                                             reason="existing job authorized once")
    assert granted == [one_time_id]

    seen_allow: list[tuple[str, bool]] = []

    def fake_scan(cfg: Any, database: Database, target: str, *,
                  allow_one_time: bool = False, **_kw: Any) -> Any:
        # Call real policy guard just like real scan_repository does
        policy = WritePolicy(cfg, database)
        if allow_one_time:
            policy.check_stop()
        else:
            policy.check_scan_repo(target)
        seen_allow.append((target, allow_one_time))
        return SimpleNamespace(
            scan_id=10, full_name=target, status="succeeded", head_sha="a" * 40,
            health_score=100, counts={}, steps=[], coverage=1.0, error=None,
            result="clean", confidence="high",
        )

    monkeypatch.setattr("nexus.intelligence.scan_service.scan_repository", fake_scan)

    class UpServices(Services):
        def docker_ok(self, *, refresh: bool = False) -> bool:
            return True

    stats = await run_worker(settings, db, services=UpServices(settings, db))
    assert stats["succeeded"] == 1 and stats["failed"] == 1
    assert seen_allow == [(f"{OWNER}/jessie", True)]
    with db.session() as s:
        j_ok = s.get(Job, one_time_id)
        j_bad = s.get(Job, unauth_id)
        assert j_ok is not None and j_ok.status == "succeeded"
        assert "one_time_scan_target" not in (j_ok.checkpoint or {})
        assert j_ok.checkpoint.get("one_time_scan_consumed") is True
        assert j_bad is not None and j_bad.status == "failed" and j_bad.attempts == 1
        assert "NEXUS_SCAN_ALLOWLIST" in (j_bad.error or "")

    # Future recurring enqueue of jessie is blocked
    scoped_q = JobQueue(db, settings=settings)
    with pytest.raises(PolicyViolation, match="NEXUS_SCAN_ALLOWLIST"):
        scoped_q.enqueue("scan", f"{OWNER}/jessie")


def test_recurring_scope_and_stop_block_all_enqueue_and_scan_boundaries(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_names = ["restaurant", "storeside", "safeguard", *TEN_ONE_TIME, "Nexus", "Typing-Agent"]
    _seed_repos(db, all_names)
    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST=AUTH_ALLOWLIST,
        NEXUS_DAILY_SCAN_LIMIT="25",
        NEXUS_AUTO_CREATE_PROJECTS="false",
        NEXUS_API_TOKEN="tok-scope",
    )
    scope = scan_scope(settings)
    assert scope == frozenset({
        f"{OWNER}/restaurant", f"{OWNER}/storeside", f"{OWNER}/safeguard",
    })
    assert is_scan_allowed(settings, f"{OWNER}/storeside")
    assert not is_scan_allowed(settings, f"{OWNER}/mystoreside")
    assert not is_scan_allowed(settings, f"{OWNER}/jessie")

    # 1. plan_daily_cycle restricts scans strictly to the 3 authorized repos
    ids = plan_daily_cycle(settings, db)
    with db.session() as s:
        scan_targets = sorted(
            j.target or "" for j in s.scalars(select(Job).where(Job.id.in_(ids),
                                                               Job.kind == "scan"))
        )
    assert scan_targets == [
        f"{OWNER}/restaurant", f"{OWNER}/safeguard", f"{OWNER}/storeside",
    ]

    # Clear queue and verify fleet --refresh only queues in-scope repos
    JobQueue(db).cancel_queued()
    with monkeypatch.context() as mp:
        mp.setattr(cli.Settings, "load", lambda *_a, **_k: settings)
        mp.setattr(cli, "Database", lambda *_a, **_k: db)
        assert cli.main(["fleet", "--refresh"]) == 0
    with db.session() as s:
        queued_targets = sorted(
            j.target or "" for j in s.scalars(select(Job).where(Job.status == "queued",
                                                               Job.kind == "scan"))
        )
    assert queued_targets == [
        f"{OWNER}/restaurant", f"{OWNER}/safeguard", f"{OWNER}/storeside",
    ]

    # 2. Direct unauthorized enqueue / scan / agent goal refused
    scoped_q = JobQueue(db, settings=settings)
    for bad in (f"{OWNER}/jessie", f"{OWNER}/mystoreside", f"{OWNER}/Nexus"):
        with pytest.raises(PolicyViolation, match="NEXUS_SCAN_ALLOWLIST"):
            scoped_q.enqueue("scan", bad)
        with pytest.raises(PolicyViolation, match="NEXUS_SCAN_ALLOWLIST"):
            scan_service.scan_repository(settings, db, bad)
        with pytest.raises(PolicyViolation, match="NEXUS_SCAN_ALLOWLIST"):
            workflows.start_goal(settings, db, "repo_review", bad, requested_by="test")

    # Empty NEXUS_SCAN_ALLOWLIST="" fails closed
    empty_settings = settings_for(tmp_path, NEXUS_SCAN_ALLOWLIST="")
    assert scan_scope(empty_settings) == frozenset()
    with pytest.raises(PolicyViolation):
        JobQueue(db, settings=empty_settings).enqueue("scan", f"{OWNER}/restaurant")

    # 3. Active STOP blocks every scan, planner, fleet --refresh, CLI, API goal, and enqueue
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stopped\n", encoding="utf-8")
    JobQueue(db).cancel_queued()
    assert plan_daily_cycle(settings, db) == []
    with monkeypatch.context() as mp:
        mp.setattr(cli.Settings, "load", lambda *_a, **_k: settings)
        mp.setattr(cli, "Database", lambda *_a, **_k: db)
        assert cli.main(["fleet", "--refresh"]) == 2
        assert cli.main(["scan", "restaurant"]) == 2
    with pytest.raises(PolicyViolation, match="emergency stop"):
        scoped_q.enqueue("scan", f"{OWNER}/restaurant")
    with pytest.raises(PolicyViolation, match="emergency stop"):
        scan_service.scan_repository(settings, db, f"{OWNER}/restaurant")
    with pytest.raises(PolicyViolation, match="emergency stop"):
        workflows.start_goal(settings, db, "repo_review", f"{OWNER}/restaurant",
                             requested_by="test")

    with TestClient(cli_app(settings, db)) as http:
        res = http.post(
            "/api/agents/goals",
            json={"kind": "repo_review", "repository": f"{OWNER}/restaurant", "reason": "check"},
            headers={"X-Nexus-Token": "tok-scope"},
        )
        assert res.status_code == 409
        pol = http.get("/api/policy").json()
        assert pol["stop"] is True
        assert pol["scan_scope"] == [
            f"{OWNER}/restaurant", f"{OWNER}/safeguard", f"{OWNER}/storeside",
        ]


def cli_app(settings: Any, db: Database) -> Any:
    from nexus.api.app import create_app

    return create_app(settings, db, health_interval_s=0)
