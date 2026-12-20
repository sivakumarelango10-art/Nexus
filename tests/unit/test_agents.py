"""Multi-agent orchestration: runtime guarantees and the real agent workflows."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from nexus import audit
from nexus.agents import workflows
from nexus.agents.messages import (
    ArchitectureProfile,
    DocReport,
    MessageError,
    ResearchBrief,
    ReviewVerdict,
    SecurityReport,
    decode,
)
from nexus.agents.roles import AGENTS, clean_summary, facts_text
from nexus.agents.runtime import AgentContext, AgentRuntime, PermanentError
from nexus.agents.store import AgentStore, GoalExists, TaskSpec
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy
from nexus.db.models import (
    AgentGoal,
    AgentLock,
    AgentMessage,
    AgentTask,
    Job,
    RepairJob,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.orchestrator.queue import JobQueue
from nexus.repair import service as repair_service
from nexus.workspace import clones
from nexus.workspace.clones import CloneResult
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import (
    BAD,
    BUGGY,
    FIXED,
    FIXTURE,
    GOOD,
    FakeRouter,
    fixture_settings_for,
    patch_env,
    reader_for,
    seed_db,
    settings_for,
    writer_for,
)

pytestmark = pytest.mark.anyio
APPROVE = {"verdict": "approve", "concerns": []}


# ====================================================================== runtime core
class Probe:
    """A configurable agent that records when it ran (to prove real overlap)."""

    def __init__(self, role: str, *, sleep: float = 0.0, fail_times: int = 0,
                 error: type[Exception] = RuntimeError) -> None:
        self.role, self.description = role, "test agent"
        self.sleep, self.fail_times, self.error = sleep, fail_times, error
        self.calls: list[tuple[int, float, float]] = []

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        start = time.monotonic()
        if len([c for c in self.calls if c[0] == ctx.task.id]) < self.fail_times:
            self.calls.append((ctx.task.id, start, time.monotonic()))
            raise self.error("planned failure")
        slept = 0.0
        while slept < self.sleep:
            await asyncio.sleep(0.02)
            slept += 0.02
            ctx.check_cancelled()
        self.calls.append((ctx.task.id, start, time.monotonic()))
        return {"seen_checkpoint": dict(ctx.task.checkpoint)}


def overlaps(calls: list[tuple[int, float, float]]) -> int:
    """Largest number of runs that were in progress at the same instant."""
    events = sorted([(s, 1) for _, s, _ in calls] + [(e, -1) for _, _, e in calls])
    best = cur = 0
    for _, step in events:
        cur += step
        best = max(best, cur)
    return best


def goal_with(db: Database, specs: list[TaskSpec], key: str = "g") -> tuple[int, list[int]]:
    store = AgentStore(db)
    goal = store.create_goal("test", "o/r", plan=TaskSpec("noop", "plan"), dedupe_key=key)
    return goal, store.add_chain(goal, specs)


def runtime(settings: Settings, db: Database, agents: dict[str, Any], **kw: Any) -> AgentRuntime:
    kw.setdefault("retry_base_s", 0)
    kw.setdefault("poll_s", 0.02)
    kw.setdefault("heartbeat_s", 0.05)
    return AgentRuntime(settings, db, agents, **kw)


def statuses(db: Database, goal_id: int) -> dict[str, str]:
    with db.session() as s:
        return {f"{t.role}.{t.step}#{t.id}": t.status for t in s.scalars(
            select(AgentTask).where(AgentTask.goal_id == goal_id))}


async def test_independent_tasks_run_in_parallel_and_locks_serialize(
        tmp_path: Path, db: Database) -> None:
    settings = settings_for(tmp_path)
    work = Probe("worker", sleep=0.3)
    agents = {"noop": Probe("noop"), "worker": work}
    goal_with(db, [TaskSpec("worker", f"w{i}") for i in range(3)], key="free")
    started = time.monotonic()
    stats = await runtime(settings, db, agents, concurrency=3).run()
    assert stats["succeeded"] == 4 and stats["max_parallel"] >= 3
    assert overlaps(work.calls) == 3 and time.monotonic() - started < 0.8

    locked = Probe("worker", sleep=0.15)
    goal_with(db, [TaskSpec("worker", f"l{i}", resources=("clone:o/r",)) for i in range(3)],
              key="locked")
    await runtime(settings, db, {"noop": Probe("noop"), "worker": locked},
                  concurrency=3).run()
    assert len(locked.calls) == 3 and overlaps(locked.calls) == 1  # one clone, one at a time
    with db.session() as s:
        assert s.scalars(select(AgentLock)).all() == []  # every lock released


async def test_role_limit_caps_concurrency(tmp_path: Path, db: Database) -> None:
    heavy = Probe("tester", sleep=0.1)
    goal_with(db, [TaskSpec("tester", f"t{i}") for i in range(3)])
    await runtime(settings_for(tmp_path), db, {"noop": Probe("noop"), "tester": heavy},
                  concurrency=4, role_limits={"tester": 1}).run()
    assert len(heavy.calls) == 3 and overlaps(heavy.calls) == 1


async def test_dependencies_order_and_skip_after_failure(tmp_path: Path, db: Database) -> None:
    broken = Probe("broken", error=PermanentError, fail_times=5)
    after = Probe("after")
    goal, ids = goal_with(db, [TaskSpec("broken", "b"), TaskSpec("after", "a", (-1,)),
                               TaskSpec("after", "always", (-2,), run_when="always")])
    stats = await runtime(settings_for(tmp_path), db, {"noop": Probe("noop"), "broken": broken,
                                                        "after": after}).run()
    assert stats["failed"] == 1 and len(broken.calls) == 1  # permanent: not retried
    st = statuses(db, goal)
    assert st[f"after.a#{ids[1]}"] == "skipped" and st[f"after.always#{ids[2]}"] == "succeeded"
    with db.session() as s:
        row = s.get(AgentGoal, goal)
        assert row is not None and row.status == "failed" and row.active_key is None


async def test_transient_failures_are_retried(tmp_path: Path, db: Database) -> None:
    flaky = Probe("flaky", fail_times=1)
    goal, [task] = goal_with(db, [TaskSpec("flaky", "f", max_attempts=2)])
    stats = await runtime(settings_for(tmp_path), db, {"noop": Probe("noop"),
                                                        "flaky": flaky}).run()
    assert stats["retried"] == 1 and stats["succeeded"] == 2
    with db.session() as s:
        row = s.get(AgentTask, task)
        assert row is not None and row.status == "succeeded" and row.attempts == 2


async def test_timeout_then_give_up(tmp_path: Path, db: Database) -> None:
    slow = Probe("slow", sleep=5)
    goal, [task] = goal_with(db, [TaskSpec("slow", "s", timeout_s=1, max_attempts=2)])
    rt = runtime(settings_for(tmp_path), db, {"noop": Probe("noop"), "slow": slow})
    for spec_task in [task]:
        with db.session() as s:  # 1 s is the smallest stored timeout; make it shorter
            s.execute(update(AgentTask).where(AgentTask.id == spec_task).values(timeout_s=0))
    stats = await rt.run()
    assert stats["timed_out"] == 2 and stats["failed"] == 1
    with db.session() as s:
        row = s.get(AgentTask, task)
        assert row is not None and row.status == "failed" and "timed out" in (row.error or "")


async def test_cancel_goal_stops_running_and_pending_tasks(tmp_path: Path, db: Database) -> None:
    long = Probe("long", sleep=10)
    goal, ids = goal_with(db, [TaskSpec("long", "l"), TaskSpec("long", "next", (-1,))])
    rt = runtime(settings_for(tmp_path), db, {"noop": Probe("noop"), "long": long})

    async def cancel_soon() -> None:
        while True:
            await asyncio.sleep(0.05)
            with db.session() as s:
                row = s.get(AgentTask, ids[0])
                if row is not None and row.status == "running":
                    break
        AgentStore(db).cancel_goal(goal, "test", "changed my mind")

    stats, _ = await asyncio.wait_for(asyncio.gather(rt.run(), cancel_soon()), timeout=10)
    assert stats["cancelled"] == 1
    st = statuses(db, goal)
    assert st[f"long.l#{ids[0]}"] == "cancelled" and st[f"long.next#{ids[1]}"] == "cancelled"
    with db.session() as s:
        row = s.get(AgentGoal, goal)
        assert row is not None and row.status == "cancelled"


async def test_crashed_owner_is_recovered_from_checkpoint(tmp_path: Path, db: Database) -> None:
    store = AgentStore(db, lease_s=600)
    goal, [task] = goal_with(db, [TaskSpec("work", "w", max_attempts=3)])
    store.promote()
    plan = store.claim("dead-worker", roles={"noop"})
    assert plan is not None
    store.complete(plan.id, "dead-worker", {})
    claimed = store.claim("dead-worker", roles={"work"})
    assert claimed is not None and claimed.id == task
    store.checkpoint(task, {"step": "half-done"})
    # the owner dies: no heartbeat, lease runs out
    with db.session() as s:
        s.execute(update(AgentTask).where(AgentTask.id == task).values(
            lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    assert store.complete(task, "someone-else", {}) is False  # a stranger cannot finish it
    work = Probe("work")
    await runtime(settings_for(tmp_path), db, {"noop": Probe("noop"), "work": work}).run()
    with db.session() as s:
        row = s.get(AgentTask, task)
        assert row is not None and row.status == "succeeded" and row.attempts == 2
        assert row.output["seen_checkpoint"] == {"step": "half-done"}
        assert any(a.action == "agent.task_recovered" for a in s.scalars(
            select(audit.AuditLog)))
    assert store.complete(task, "dead-worker", {}) is False  # late result is dropped


async def test_two_runtimes_never_run_a_task_twice(tmp_path: Path, db: Database) -> None:
    shared = Probe("worker", sleep=0.05)
    goal_with(db, [TaskSpec("worker", f"w{i}") for i in range(8)])
    settings = settings_for(tmp_path)
    agents = {"noop": Probe("noop"), "worker": shared}
    await asyncio.gather(runtime(settings, db, agents, owner="a", concurrency=2).run(),
                         runtime(settings, db, agents, owner="b", concurrency=2).run())
    ids = [c[0] for c in shared.calls]
    assert len(ids) == 8 and len(set(ids)) == 8


def test_duplicate_goals_and_messages_are_idempotent(db: Database) -> None:
    store = AgentStore(db)
    goal = store.create_goal("repair", "o/r", plan=TaskSpec("manager", "plan"))
    with pytest.raises(GoalExists) as exists:
        store.create_goal("repair", "O/R", plan=TaskSpec("manager", "plan"))
    assert exists.value.goal_id == goal
    brief = ResearchBrief(repository="o/r", notes=["n"])
    first = store.send(goal, 1, "research", brief)
    assert store.send(goal, 1, "research", brief) == first  # redelivery: one message
    with db.session() as s:
        assert len(s.scalars(select(AgentMessage)).all()) == 1
    with pytest.raises(MessageError):
        decode("ResearchBrief", {"repository": "o/r", "unexpected": 1})
    with pytest.raises(MessageError):
        decode("NoSuchMessage", {})


async def test_ai_budget_is_enforced_per_goal(tmp_path: Path, db: Database) -> None:
    class Greedy:
        role, description = "greedy", "spends AI calls"

        async def run(self, ctx: AgentContext) -> dict[str, Any]:
            router = ctx.router()
            from nexus.ai.models import AIRequest

            for _ in range(3):
                await router.generate(AIRequest("t", "p"))
            return {}

    class Services:
        def router(self) -> FakeRouter:
            return FakeRouter([{"x": 1}])

    store = AgentStore(db)
    goal = store.create_goal("test", "o/r", plan=TaskSpec("greedy", "g"), ai_calls=2)
    stats = await runtime(settings_for(tmp_path), db, {"greedy": Greedy()},
                          services=Services()).run()
    assert stats["failed"] == 1
    with db.session() as s:
        row = s.get(AgentGoal, goal)
        task = s.scalars(select(AgentTask)).one()
        assert row is not None and row.ai_calls_used == 2 and task.attempts == 1
        assert "budget" in (task.error or "")


async def test_stop_file_and_deadline(tmp_path: Path, db: Database) -> None:
    settings = settings_for(tmp_path)
    work = Probe("work")
    goal_with(db, [TaskSpec("work", "w")])
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    stats = await runtime(settings, db, {"noop": Probe("noop"), "work": work}).run()
    assert stats.get("stopped") == 1 and work.calls == []
    settings.stop_file.unlink()

    store = AgentStore(db)
    late = store.create_goal("test", "o/late", plan=TaskSpec("work", "w"), seconds=1)
    with db.session() as s:
        s.execute(update(AgentGoal).where(AgentGoal.id == late).values(
            deadline_at=datetime.now(UTC) - timedelta(seconds=1)))
    await runtime(settings, db, {"noop": Probe("noop"), "work": work}).run()
    with db.session() as s:
        row = s.get(AgentGoal, late)
        assert row is not None and row.status == "failed" and "time budget" in (row.error or "")


def test_agents_and_jobs_never_share_a_clone(db: Database) -> None:
    store = AgentStore(db)
    goal = store.create_goal("test", "o/r", plan=TaskSpec("work", "w",
                                                          resources=("clone:o/r",)))
    queue = JobQueue(db)
    job = queue.enqueue("scan", "o/r")
    claimed = queue.claim("w1")
    assert job is not None and claimed is not None and claimed.id == job
    assert store.claim("agent") is None  # the running scan holds the clone
    queue.complete(job, {})
    task = store.claim("agent")
    assert task is not None and task.goal_id == goal
    queue.enqueue("scan", "o/r")
    assert queue.claim("w1") is None  # now the agent holds it
    store.complete(task.id, "agent", {})
    assert queue.claim("w1") is not None


# ====================================================================== real agents
class FakeServices:
    def __init__(self, router: FakeRouter, writer: Any = None, reader: Any = None) -> None:
        self._router, self._writer, self._reader = router, writer, reader

    def router(self) -> FakeRouter:
        return self._router

    async def writer(self) -> Any:
        return self._writer

    async def reader(self) -> Any:
        return self._reader


async def run_repair(tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
                     answers: list[dict[str, Any]], **env: str
                     ) -> tuple[int, FakeRemote, FakeRouter, Settings]:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    seed_db(db, head)
    settings = fixture_settings_for(tmp_path, **env)
    router = FakeRouter(answers)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, created = workflows.start_goal(settings, db, "repair", FIXTURE,
                                             requested_by="test")
        assert created
        rt = workflows.build_runtime(settings, db, FakeServices(router, w, r),
                                     retry_base_s=0, poll_s=0.02, heartbeat_s=0.05)
        await rt.run()
    return goal, remote, router, settings


def goal_row(db: Database, goal_id: int) -> AgentGoal:
    with db.session() as s:
        row = s.get(AgentGoal, goal_id)
        assert row is not None
        s.expunge(row)
        return row


async def test_repair_goal_runs_every_agent_and_merges_on_the_fixture(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    goal, remote, router, settings = await run_repair(tmp_path, db, monkeypatch,
                                                      [GOOD, APPROVE])
    row = goal_row(db, goal)
    assert row.status == "succeeded" and row.summary["result"] == "pr_opened", row.summary
    with db.session() as s:
        rj = s.scalars(select(RepairJob)).one()
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        merged = await repair_service.merge_approved_pr(settings, db, rj.id, writer=w, reader=r)
    assert merged.status == "merged"
    assert remote.files_at(FIXTURE, "main")["calc.py"] == FIXED
    roles = [t["role"] for t in workflows.task_rows(db, goal)]
    assert roles == ["manager", "research", "developer", "tester", "security", "reviewer",
                     "devops", "documentation"]
    assert [r.task for r in router.requests] == ["repair_patch", "review"]
    with db.session() as s:
        types = [m.type for m in s.scalars(select(AgentMessage).where(
            AgentMessage.goal_id == goal).order_by(AgentMessage.id))]
        verdict = decode("ReviewVerdict", s.scalars(select(AgentMessage.payload).where(
            AgentMessage.type == "ReviewVerdict")).one())
        assert audit.verify(s).ok
    assert types == ["RepairStarted", "ResearchBrief", "PatchProposal", "VerificationReport",
                     "SecurityReport", "ReviewVerdict", "DevOpsReport", "DocReport"]
    assert isinstance(verdict, ReviewVerdict) and verdict.verdict == "approve"
    assert verdict.independent_model is False  # same local model: reported, not hidden
    report = Path(row.summary["report"])
    assert report.is_file() and "VerificationReport" in report.read_text(encoding="utf-8")


async def test_failed_verification_is_replanned_with_feedback(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    goal, remote, router, _ = await run_repair(tmp_path, db, monkeypatch, [BAD, GOOD, APPROVE])
    assert goal_row(db, goal).summary["result"] == "pr_opened"
    steps = [(t["role"], t["status"]) for t in workflows.task_rows(db, goal)]
    assert steps.count(("developer", "succeeded")) == 2
    assert steps.count(("tester", "succeeded")) == 2
    assert "could not be applied" in router.requests[1].prompt


async def test_no_verified_patch_gives_up_without_writing(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    goal, remote, _, _ = await run_repair(tmp_path, db, monkeypatch, [BAD])
    row = goal_row(db, goal)
    assert row.summary["result"] == "no_verified_patch" and remote.writes() == []
    st = {t["role"]: t["status"] for t in workflows.task_rows(db, goal)}
    assert st["security"] == st["reviewer"] == st["devops"] == "skipped"
    assert st["documentation"] == "succeeded"
    with db.session() as s:
        assert s.scalars(select(ScanFinding.status)).one() == "open"
        assert s.scalars(select(RepairJob.status)).one() == "failed"


async def test_failed_fixes_are_remembered_and_briefed_to_the_next_developer(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus.memory import service as memory

    goal, remote, _, settings = await run_repair(tmp_path, db, monkeypatch, [BAD])
    assert goal_row(db, goal).summary["result"] == "no_verified_patch"
    kinds = sorted(r["kind"] for r in memory.list_entries(db, repository=FIXTURE))
    assert "failed_fix" in kinds and "execution" in kinds and "policy" in kinds
    router = FakeRouter([GOOD, APPROVE])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        second, created = workflows.start_goal(settings, db, "repair", FIXTURE,
                                               requested_by="test")
        assert created and second != goal
        await workflows.build_runtime(settings, db, FakeServices(router, w, r), retry_base_s=0,
                                      poll_s=0.02, heartbeat_s=0.05).run()
    patch_prompts = [q.prompt for q in router.requests if q.task == "repair_patch"]
    assert patch_prompts and "Earlier fixes for this finding that failed" in patch_prompts[0]
    assert "could not be applied" in patch_prompts[0]
    assert goal_row(db, second).summary["result"] == "pr_opened"
    assert memory.list_entries(db, repository=FIXTURE)


async def test_reviewer_blocks_a_fix_that_silences_a_warning(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    silenced = {"explanation": "fixed", "edits": [{
        "path": "calc.py", "search": "/ len(values) + 1", "replace": "/ len(values)  # noqa"}]}
    goal, remote, _, _ = await run_repair(tmp_path, db, monkeypatch, [silenced, APPROVE])
    assert goal_row(db, goal).summary["result"] == "blocked"
    assert remote.writes() == []
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert job.status == "blocked" and "no_suppression" in (job.error or "")
        assert s.scalars(select(ScanFinding.status)).one() == "open"


async def test_assist_mode_through_agents_waits_for_approval(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    seed_db(db, head)
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    AutonomyPolicy(settings, db).set_repository(FIXTURE, "test", "assist trial",
                                                fields={"mode": 3})
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, _ = workflows.start_goal(settings, db, "repair", FIXTURE, requested_by="test")
        await workflows.build_runtime(settings, db, FakeServices(FakeRouter([GOOD, APPROVE]),
                                                                 w, r),
                                      retry_base_s=0, poll_s=0.02).run()
    assert goal_row(db, goal).summary["result"] == "awaiting_approval"
    assert remote.repos[FIXTURE].pulls == {}


async def test_crash_mid_repair_resumes_without_asking_the_model_again(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    seed_db(db, head)
    settings = fixture_settings_for(tmp_path)
    router = FakeRouter([GOOD, APPROVE])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        services = FakeServices(router, w, r)
        goal, _ = workflows.start_goal(settings, db, "repair", FIXTURE, requested_by="test")
        # run until the developer has finished, then "crash" while the tester holds a lease
        await workflows.build_runtime(settings, db, services, retry_base_s=0,
                                      poll_s=0.02, concurrency=1).run(max_tasks=3)
        store = AgentStore(db)
        store.promote()
        tester = store.claim("crashed-process", roles={"tester"})
        assert tester is not None
        with db.session() as s:
            s.execute(update(AgentTask).where(AgentTask.id == tester.id).values(
                lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await workflows.build_runtime(settings, db, services, retry_base_s=0,
                                      poll_s=0.02).run()
    assert goal_row(db, goal).summary["result"] == "pr_opened"
    assert [r.task for r in router.requests] == ["repair_patch", "review"]


async def test_repo_review_goal(tmp_path: Path, db: Database,
                                monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    seed_db(db, head)
    with db.session() as s:
        s.execute(update(RepositoryScan).values(finished_at=datetime.now(UTC)))
    tree = tmp_path / "clone"
    (tree / ".github" / "workflows").mkdir(parents=True)
    (tree / ".github" / "workflows" / "ci.yml").write_text("on: push\n", encoding="utf-8")
    (tree / "calc.py").write_text(BUGGY, encoding="utf-8")
    (tree / "requirements.txt").write_text("fastapi\npytest\n", encoding="utf-8")
    (tree / "tests").mkdir()
    (tree / "tests" / "test_calc.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(clones, "ensure_clone",
                        lambda *_a, **_k: CloneResult(FIXTURE, tree, head, "unchanged"))
    settings = settings_for(tmp_path)
    summary = {"verdict": "ok"}
    async with reader_for(remote) as r:
        goal, _ = workflows.start_goal(settings, db, "repo_review", FIXTURE,
                                       requested_by="test")
        stats = await workflows.build_runtime(
            settings, db, FakeServices(FakeRouter([{"text": "x"}]), None, r),
            retry_base_s=0, poll_s=0.02).run()
    row = goal_row(db, goal)
    assert row.status == "succeeded", (stats, workflows.task_rows(db, goal))
    assert stats["max_parallel"] >= 2  # scan and CI inspection ran side by side
    with db.session() as s:
        arch = decode("ArchitectureProfile", s.scalars(select(AgentMessage.payload).where(
            AgentMessage.type == "ArchitectureProfile")).one())
        sec = decode("SecurityReport", s.scalars(select(AgentMessage.payload).where(
            AgentMessage.type == "SecurityReport")).one())
        doc = decode("DocReport", s.scalars(select(AgentMessage.payload).where(
            AgentMessage.type == "DocReport")).one())
    assert isinstance(arch, ArchitectureProfile) and isinstance(sec, SecurityReport)
    assert "FastAPI" in arch.frameworks and arch.ci == ["ci.yml"]
    assert sec.verdict == "attention"  # one open high finding
    assert isinstance(doc, DocReport) and Path(doc.path).is_file()
    assert summary


def test_duplicate_repair_goal_is_not_started(tmp_path: Path, db: Database) -> None:
    settings = fixture_settings_for(tmp_path)
    first, created = workflows.start_goal(settings, db, "repair", FIXTURE, requested_by="a")
    again, created_again = workflows.start_goal(settings, db, "repair", FIXTURE.upper(),
                                                requested_by="b")
    assert created and not created_again and again == first
    with pytest.raises(ValueError):
        workflows.start_goal(settings, db, "rewrite_everything", FIXTURE, requested_by="a")


def test_every_role_is_registered() -> None:
    assert set(AGENTS) == {"manager", "research", "architect", "analyst", "developer",
                           "tester", "security", "reviewer", "devops", "documentation"}
    assert all(a.description for a in AGENTS.values())
    assert repair_service.REPAIR_ERRORS and Job and AgentLock


async def test_unsatisfiable_dependencies_fail_instead_of_hanging(tmp_path: Path,
                                                                  db: Database) -> None:
    goal, ids = goal_with(db, [TaskSpec("work", "a", (10_000,)), TaskSpec("work", "b", (-1,))])
    with db.session() as s:  # a planning bug: a waits for b, b waits for a
        s.execute(update(AgentTask).where(AgentTask.id == ids[0]).values(depends_on=[ids[1]]))
    stats = await asyncio.wait_for(runtime(settings_for(tmp_path), db,
                                           {"noop": Probe("noop"), "work": Probe("work")}).run(),
                                   timeout=10)
    assert stats["succeeded"] == 1  # only the planning task
    assert goal_row(db, goal).status == "failed"
    assert set(statuses(db, goal).values()) == {"succeeded", "failed"}


def test_agents_api(tmp_path: Path, db: Database) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    settings = settings_for(tmp_path, NEXUS_API_TOKEN="tok-agents")
    seed_db(db, "a" * 40)
    launched: list[int] = []

    def fake_launch(_settings: object, _db: object) -> int:
        launched.append(1)
        return 99

    tok = {"X-Nexus-Token": "tok-agents"}
    body = {"kind": "repo_review", "repository": FIXTURE, "reason": "weekly check"}
    with TestClient(create_app(settings, db, health_interval_s=0,
                               worker_launcher=fake_launch)) as http:
        overview = http.get("/api/agents").json()
        assert len(overview["roles"]) == 10 and overview["running_tasks"] == 0
        assert {r["state"] for r in overview["roles"]} == {"idle"}
        assert http.get("/api/state").json()["agents"]["active_goals"] == 0
        assert http.post("/api/agents/goals", json=body).status_code == 401
        assert http.post("/api/agents/goals", json={**body, "reason": "x"},
                         headers=tok).status_code == 400
        assert http.post("/api/agents/goals", json={**body, "kind": "rm -rf"},
                         headers=tok).status_code == 400
        assert http.post("/api/agents/goals", json={**body, "repository": "o/unknown"},
                         headers=tok).status_code == 404
        started = http.post("/api/agents/goals", json=body, headers=tok).json()
        assert started["created"] and started["job_id"] and launched == [1]
        again = http.post("/api/agents/goals", json=body, headers=tok).json()
        assert again["goal_id"] == started["goal_id"] and not again["created"]
        detail = http.get(f"/api/agents/goals/{started['goal_id']}").json()
        assert detail["status"] == "planned" and detail["tasks"][0]["role"] == "manager"
        assert http.get("/api/agents/goals/999").status_code == 404
        cancel = f"/api/agents/goals/{started['goal_id']}/cancel"
        assert http.post(cancel, json={"reason": "not now"}).status_code == 401
        assert http.post(cancel, json={"reason": "not now"}, headers=tok).json()["result"] \
            == "requested"
        assert http.post(cancel, json={"reason": "not now"}, headers=tok).status_code == 409


def test_architecture_summary_rejects_model_reasoning() -> None:
    fallback = "Python project with pytest; no CI."
    # observed from qwen3:4b on the fixture: the reply was its reasoning, not a summary
    assert clean_summary("We are given a JSON object with specific facts about the repository. "
                         "The task: Summarize...", fallback) == fallback
    assert clean_summary("<think>hmm</think>", fallback) == fallback
    assert clean_summary("x" * 1000, fallback) == fallback
    four = "A Python service. It uses pytest. It has no CI. It ships a Dockerfile."
    assert clean_summary(four, fallback) == "A Python service. It uses pytest. It has no CI."
    assert clean_summary("<think>plan</think> A small Flask app.", fallback) == "A small Flask app."


def test_architecture_facts_are_plain_lines_not_json() -> None:
    profile = {"languages": {"Python": 3}, "frameworks": [], "package_managers": ["pip"],
               "projects": [{"path": ".", "kind": "python", "manager": "pip", "tests": "pytest"}],
               "ci": [], "containers": False, "layout": ["app/", "tests/"]}
    text = facts_text("fixture", profile)
    assert "{" not in text
    assert "- Languages (files): Python (3)" in text
    assert "- Projects: . (python, pip, tests: pytest)" in text
    assert "- CI workflows: none" in text
