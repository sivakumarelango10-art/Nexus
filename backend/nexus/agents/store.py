"""Durable agent state in SQLite: goals, tasks (leased), typed messages and resource locks.

Every state change is a short transaction, so any number of runtimes (threads or processes) can
share one database. A task is claimed with a compare-and-set (`ready` → `running`); the locks it
needs are taken in the same transaction, so two tasks that need the same managed clone never run
at the same time, while unrelated tasks run in parallel.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError

from nexus import audit
from nexus.agents.messages import AnyMessage, MessageError, decode, encode
from nexus.db.models import AgentGoal, AgentLock, AgentMessage, AgentTask, Job
from nexus.db.session import Database
from nexus.redaction import redact

log = logging.getLogger(__name__)
ACTOR = "agents"
TERMINAL = ("succeeded", "failed", "cancelled", "skipped")
ACTIVE_GOAL = ("planned", "running")


def now() -> datetime:
    return datetime.now(UTC)


class GoalExists(Exception):  # noqa: N818 - a signal carrying the existing goal id
    def __init__(self, goal_id: int) -> None:
        super().__init__(f"goal {goal_id} is already doing this")
        self.goal_id = goal_id


class BudgetExceeded(RuntimeError):
    """The goal has used its AI-call or time budget."""


@dataclass(frozen=True)
class TaskSpec:
    role: str
    step: str
    after: tuple[int, ...] = ()
    input: dict[str, Any] | None = None
    resources: tuple[str, ...] = ()
    run_when: str = "success"
    priority: int = 100
    max_attempts: int = 2
    timeout_s: int = 900


@dataclass(frozen=True)
class ClaimedTask:
    id: int
    goal_id: int
    role: str
    step: str
    input: dict[str, Any]
    checkpoint: dict[str, Any]
    attempts: int
    max_attempts: int
    timeout_s: int
    resources: tuple[str, ...]
    goal_kind: str
    goal_target: str | None
    goal_params: dict[str, Any]


class AgentStore:
    def __init__(self, db: Database, lease_s: int = 600) -> None:
        self.db = db
        self.lease_s = lease_s

    # ------------------------------------------------------------------ goals
    def create_goal(self, kind: str, target: str | None, *, params: dict[str, Any] | None = None,
                    plan: TaskSpec, dedupe_key: str | None = None, requested_by: str = "system",
                    ai_calls: int = 8, seconds: int | None = 3600) -> int:
        """Create a goal with its first (planning) task. Raises GoalExists when an active goal
        already has the same dedupe key: the same work is never started twice."""
        key = dedupe_key or f"{kind}:{(target or '').lower()}"
        with self.db.session() as s:
            existing = s.scalars(select(AgentGoal.id).where(AgentGoal.active_key == key)).first()
            if existing is not None:
                raise GoalExists(existing)
        try:
            with self.db.session() as s:
                goal = AgentGoal(kind=kind, target=target, params=params or {}, active_key=key,
                                 requested_by=requested_by, ai_calls_budget=ai_calls,
                                 deadline_at=now() + timedelta(seconds=seconds)
                                 if seconds else None)
                s.add(goal)
                s.flush()
                s.add(self._task_row(goal.id, plan))
                audit.append(s, ACTOR, "agent.goal_created", target,
                             {"goal_id": goal.id, "kind": kind, "by": requested_by})
                return goal.id
        except IntegrityError as exc:  # another process created it between check and insert
            with self.db.session() as s:
                existing = s.scalars(select(AgentGoal.id).where(
                    AgentGoal.active_key == key)).first()
            if existing is None:
                raise
            raise GoalExists(existing) from exc

    @staticmethod
    def _task_row(goal_id: int, spec: TaskSpec) -> AgentTask:
        return AgentTask(goal_id=goal_id, role=spec.role, step=spec.step,
                         depends_on=list(spec.after), input=spec.input or {},
                         resources=list(spec.resources), run_when=spec.run_when,
                         priority=spec.priority, max_attempts=spec.max_attempts,
                         timeout_s=spec.timeout_s,
                         status="waiting" if spec.after else "ready")

    def add_tasks(self, goal_id: int, specs: list[TaskSpec]) -> list[int]:
        """Add tasks to a goal; `after` refers to task ids (use the returned ids to chain)."""
        ids: list[int] = []
        with self.db.session() as s:
            for spec in specs:
                row = self._task_row(goal_id, spec)
                s.add(row)
                s.flush()
                ids.append(row.id)
        return ids

    def add_chain(self, goal_id: int, specs: list[TaskSpec]) -> list[int]:
        """Add tasks where each spec's `after` may use negative indexes into this chain
        (-1 = the previous spec), resolved to real ids."""
        ids: list[int] = []
        with self.db.session() as s:
            for spec in specs:
                after = tuple(ids[len(ids) + a] if a < 0 else a for a in spec.after)
                row = self._task_row(goal_id, TaskSpec(**{**spec.__dict__, "after": after}))
                s.add(row)
                s.flush()
                ids.append(row.id)
        return ids

    def repoint(self, goal_id: int, old: int, new: int, keep: tuple[int, ...] = ()) -> int:
        """Make waiting tasks that waited for `old` wait for `new` instead (replanning).
        Tasks in `keep` (the replacement chain itself) are left alone."""
        changed = 0
        with self.db.session() as s:
            for task in s.scalars(select(AgentTask).where(AgentTask.goal_id == goal_id,
                                                          AgentTask.status == "waiting")):
                if task.id in keep:
                    continue
                deps = list(task.depends_on or [])
                if old in deps:
                    task.depends_on = [new if d == old else d for d in deps]
                    changed += 1
        return changed

    def skip_waiting(self, goal_id: int, roles: tuple[str, ...], reason: str) -> int:
        with self.db.session() as s:
            result = s.execute(update(AgentTask).where(
                AgentTask.goal_id == goal_id, AgentTask.status.in_(("waiting", "ready")),
                AgentTask.role.in_(roles)).values(status="skipped", error=reason[:500],
                                                  finished_at=now()))
            return int(getattr(result, "rowcount", 0) or 0)

    def cancel_goal(self, goal_id: int, actor: str, reason: str) -> str:
        with self.db.session() as s:
            goal = s.get(AgentGoal, goal_id)
            if goal is None:
                return "missing"
            if goal.status not in ACTIVE_GOAL:
                return goal.status
            if goal.cancel_requested:
                return "cancelling"
            goal.cancel_requested = True
            s.execute(update(AgentTask).where(
                AgentTask.goal_id == goal_id, AgentTask.status.in_(("waiting", "ready")))
                .values(status="cancelled", finished_at=now(), error="goal cancelled"))
            audit.append(s, actor, "agent.goal_cancel_requested", goal.target,
                         {"goal_id": goal_id, "reason": redact(reason)[:300]})
            return "requested"

    def cancel_requested(self, goal_id: int) -> bool:
        with self.db.session() as s:
            goal = s.get(AgentGoal, goal_id)
            if goal is None:
                return True
            return bool(goal.cancel_requested) or bool(
                goal.deadline_at and goal.deadline_at < now())

    # ------------------------------------------------------------------ budget
    def consume_ai_call(self, goal_id: int) -> int:
        """Reserve one AI call from the goal's budget (atomic). Raises BudgetExceeded."""
        with self.db.session() as s:
            result = s.execute(update(AgentGoal).where(
                AgentGoal.id == goal_id,
                AgentGoal.ai_calls_used < AgentGoal.ai_calls_budget).values(
                ai_calls_used=AgentGoal.ai_calls_used + 1))
            if not getattr(result, "rowcount", 0):
                goal = s.get(AgentGoal, goal_id)
                budget = goal.ai_calls_budget if goal else 0
                raise BudgetExceeded(f"AI-call budget of {budget} for goal {goal_id} is used up")
            goal = s.get(AgentGoal, goal_id)
            return goal.ai_calls_used if goal else 0

    # ------------------------------------------------------------------ scheduling
    def promote(self) -> int:
        """waiting → ready when its dependencies allow it; → skipped when a dependency it needed
        did not succeed."""
        changed = 0
        with self.db.session() as s:
            waiting = list(s.scalars(select(AgentTask).where(AgentTask.status == "waiting")))
            if not waiting:
                return 0
            dep_ids = {int(d) for t in waiting for d in (t.depends_on or [])}
            states = dict(s.execute(select(AgentTask.id, AgentTask.status).where(
                AgentTask.id.in_(dep_ids))).all()) if dep_ids else {}
            for task in waiting:
                deps = [states.get(int(d), "missing") for d in (task.depends_on or [])]
                if any(d not in TERMINAL for d in deps if d != "missing"):
                    continue
                if task.run_when == "always" or all(d == "succeeded" for d in deps):
                    task.status, task.run_after = "ready", now()
                else:
                    task.status, task.finished_at = "skipped", now()
                    task.error = "a task it depends on did not succeed"
                changed += 1
        return changed

    def claim(self, owner: str, role_limits: dict[str, int] | None = None,
              roles: set[str] | None = None) -> ClaimedTask | None:
        """Claim the most urgent ready task this owner may run now, with its locks."""
        limits = role_limits or {}
        stamp = now()
        try:
            with self.db.session() as s:
                running = dict(s.execute(select(AgentTask.role, func.count(AgentTask.id)).where(
                    AgentTask.status == "running").group_by(AgentTask.role)).all())
                busy_jobs = {t.lower() for t in s.scalars(select(Job.target).where(
                    Job.status == "running", Job.target.is_not(None))) if t}
                candidates = s.execute(select(AgentTask, AgentGoal).join(
                    AgentGoal, AgentGoal.id == AgentTask.goal_id).where(
                    AgentTask.status == "ready", AgentTask.run_after <= stamp,
                    AgentGoal.cancel_requested.is_(False),
                    AgentGoal.status.in_(ACTIVE_GOAL)).order_by(
                    AgentTask.priority, AgentTask.id).limit(25)).all()
                for task, goal in candidates:
                    if roles is not None and task.role not in roles:
                        continue
                    if running.get(task.role, 0) >= limits.get(task.role, 1_000):
                        continue
                    resources = [str(r) for r in task.resources or []]
                    if any(r.startswith("clone:") and r[6:].lower() in busy_jobs
                           for r in resources):
                        continue  # a scan/repair job outside the agents is using that clone
                    nested = s.begin_nested()
                    if not self._take_locks(s, resources, task.id, owner, stamp):
                        nested.rollback()
                        continue
                    result = s.execute(update(AgentTask).where(
                        AgentTask.id == task.id, AgentTask.status == "ready").values(
                        status="running", lease_owner=owner, attempts=AgentTask.attempts + 1,
                        started_at=stamp,
                        lease_expires_at=stamp + timedelta(seconds=self.lease_s)))
                    if getattr(result, "rowcount", 0) != 1:
                        nested.rollback()
                        continue
                    nested.commit()
                    if goal.status == "planned":
                        goal.status, goal.started_at = "running", stamp
                    s.flush()
                    s.refresh(task)
                    return ClaimedTask(task.id, goal.id, task.role, task.step,
                                       dict(task.input or {}), dict(task.checkpoint or {}),
                                       task.attempts, task.max_attempts, task.timeout_s,
                                       tuple(resources), goal.kind, goal.target,
                                       dict(goal.params or {}))
        except OperationalError as exc:  # database busy: another runtime is writing; retry
            log.debug("claim skipped: %s", exc)
        return None

    def _take_locks(self, s: Any, resources: list[str], task_id: int, owner: str,
                    stamp: datetime) -> bool:
        expires = stamp + timedelta(seconds=self.lease_s)
        for resource in resources:
            stmt = sqlite_insert(AgentLock).values(
                resource=resource, task_id=task_id, owner=owner, expires_at=expires)
            stmt = stmt.on_conflict_do_update(
                index_elements=[AgentLock.resource],
                set_={"task_id": task_id, "owner": owner, "expires_at": expires},
                where=or_(AgentLock.expires_at < stamp, AgentLock.task_id == task_id))
            if getattr(s.execute(stmt), "rowcount", 0) != 1:
                return False
        return True

    def locked_resources(self) -> set[str]:
        with self.db.session() as s:
            return set(s.scalars(select(AgentLock.resource).where(
                AgentLock.expires_at >= now())))

    def heartbeat(self, task_id: int, owner: str) -> bool:
        """Extend the lease and locks. False when the task is no longer this owner's."""
        stamp = now()
        expires = stamp + timedelta(seconds=self.lease_s)
        with self.db.session() as s:
            result = s.execute(update(AgentTask).where(
                AgentTask.id == task_id, AgentTask.status == "running",
                AgentTask.lease_owner == owner).values(lease_expires_at=expires))
            if getattr(result, "rowcount", 0) != 1:
                return False
            s.execute(update(AgentLock).where(AgentLock.task_id == task_id).values(
                expires_at=expires))
            return True

    def checkpoint(self, task_id: int, data: dict[str, Any]) -> None:
        with self.db.session() as s:
            task = s.get(AgentTask, task_id)
            if task is not None:
                task.checkpoint = {**(task.checkpoint or {}), **data}

    def _release(self, s: Any, task_id: int) -> None:
        for lock in s.scalars(select(AgentLock).where(AgentLock.task_id == task_id)):
            s.delete(lock)

    def owns(self, task_id: int, owner: str) -> bool:
        with self.db.session() as s:
            task = s.get(AgentTask, task_id)
            return bool(task and task.status == "running" and task.lease_owner == owner)

    def complete(self, task_id: int, owner: str, output: dict[str, Any]) -> bool:
        with self.db.session() as s:
            task = s.get(AgentTask, task_id)
            if task is None or task.status != "running" or task.lease_owner != owner:
                return False  # lost the lease (recovered elsewhere): drop this result
            task.status, task.output, task.error = "succeeded", output, None
            task.finished_at, task.lease_owner, task.lease_expires_at = now(), None, None
            self._release(s, task_id)
            return True

    def fail(self, task_id: int, owner: str, error: str, *, retryable: bool,
             retry_base_s: float = 30) -> str:
        with self.db.session() as s:
            task = s.get(AgentTask, task_id)
            if task is None or task.status != "running" or task.lease_owner != owner:
                return "lost"
            task.error = redact(error)[:2000]
            task.lease_owner, task.lease_expires_at = None, None
            self._release(s, task_id)
            if retryable and task.attempts < task.max_attempts:
                task.status = "ready"
                task.run_after = now() + timedelta(
                    seconds=retry_base_s * 2 ** max(0, task.attempts - 1))
            else:
                task.status, task.finished_at = "failed", now()
            return task.status

    def mark_cancelled(self, task_id: int, owner: str, reason: str) -> None:
        with self.db.session() as s:
            task = s.get(AgentTask, task_id)
            if task is None or task.lease_owner != owner:
                return
            task.status, task.error, task.finished_at = "cancelled", reason[:500], now()
            task.lease_owner, task.lease_expires_at = None, None
            self._release(s, task_id)

    def recover_expired(self) -> list[int]:
        """Tasks whose owner stopped heart-beating (crash, kill, sleep): run again from their
        checkpoint, or fail once out of attempts. Their locks are freed."""
        stamp = now()
        recovered: list[int] = []
        with self.db.session() as s:
            for task in s.scalars(select(AgentTask).where(
                    AgentTask.status == "running", AgentTask.lease_expires_at < stamp)):
                self._release(s, task.id)
                task.lease_owner, task.lease_expires_at = None, None
                if task.attempts < task.max_attempts:
                    task.status, task.run_after = "ready", stamp
                    task.error = "owner stopped responding; re-run from its checkpoint"
                else:
                    task.status, task.finished_at = "failed", stamp
                    task.error = "owner stopped responding and no attempts are left"
                recovered.append(task.id)
                audit.append(s, ACTOR, "agent.task_recovered", None,
                             {"task_id": task.id, "status": task.status})
        return recovered

    def enforce_deadlines(self) -> int:
        """Goals past their time budget: their unstarted tasks are cancelled."""
        stamp = now()
        changed = 0
        with self.db.session() as s:
            for goal in s.scalars(select(AgentGoal).where(
                    AgentGoal.status.in_(ACTIVE_GOAL), AgentGoal.deadline_at < stamp)):
                result = s.execute(update(AgentTask).where(
                    AgentTask.goal_id == goal.id,
                    AgentTask.status.in_(("waiting", "ready"))).values(
                    status="cancelled", finished_at=stamp, error="time budget exhausted"))
                changed += int(getattr(result, "rowcount", 0) or 0)
                goal.error = goal.error or "time budget exhausted"
        return changed

    def finalize_goals(self, outcome: Any = None) -> list[int]:
        """Close goals whose tasks are all finished. `outcome(goal, tasks)` may set the goal's
        status and summary; by default any failed task fails the goal."""
        done: list[int] = []
        with self.db.session() as s:
            for goal in s.scalars(select(AgentGoal).where(AgentGoal.status.in_(ACTIVE_GOAL))):
                tasks = list(s.scalars(select(AgentTask).where(AgentTask.goal_id == goal.id)))
                waiting = [t for t in tasks if t.status == "waiting"]
                state = {t.id: t.status for t in tasks}
                # stuck = nothing can run and every waiting task waits on another unfinished
                # task (a cycle); a task whose dependencies just finished is not stuck
                if waiting and not any(t.status in ("ready", "running") for t in tasks) and \
                        all(any(state.get(int(d), "succeeded") not in TERMINAL
                                for d in (t.depends_on or [])) for t in waiting):
                    # nothing can ever release them (a planning bug): fail, never hang
                    for t in waiting:
                        t.status, t.finished_at = "failed", now()
                        t.error = "its dependencies can never complete"
                if not tasks or any(t.status not in TERMINAL for t in tasks):
                    continue
                status = "succeeded"
                if goal.cancel_requested:
                    status = "cancelled"
                elif any(t.status == "failed" for t in tasks) or goal.error:
                    status = "failed"
                summary: dict[str, Any] = {
                    "tasks": {st: sum(1 for t in tasks if t.status == st)
                              for st in {t.status for t in tasks}},
                    "ai_calls": goal.ai_calls_used}
                if outcome is not None:
                    status, extra = outcome(goal, tasks, status)
                    summary.update(extra)
                goal.status, goal.summary, goal.finished_at = status, summary, now()
                goal.active_key = None
                audit.append(s, ACTOR, f"agent.goal_{status}", goal.target,
                             {"goal_id": goal.id, "kind": goal.kind, **summary})
                done.append(goal.id)
        return done

    def has_work(self) -> tuple[bool, datetime | None]:
        """(anything left to do, earliest time a ready task may run)."""
        with self.db.session() as s:
            open_tasks = s.scalars(select(func.count(AgentTask.id)).join(
                AgentGoal, AgentGoal.id == AgentTask.goal_id).where(
                AgentGoal.status.in_(ACTIVE_GOAL),
                AgentTask.status.in_(("waiting", "ready", "running")))).one()
            due = s.scalars(select(func.min(AgentTask.run_after)).where(
                AgentTask.status == "ready")).one()
            return bool(open_tasks), due

    # ------------------------------------------------------------------ messages
    def send(self, goal_id: int, sender_task_id: int | None, sender_role: str,
             message: AnyMessage, *, recipient: str = "*", key: str = "") -> int:
        """Store a validated message once. A repeat with the same key returns the first id."""
        type_name, payload = encode(message)
        dedupe = f"t{sender_task_id}:{type_name}:{key}"[:160]
        try:
            with self.db.session() as s:
                row = AgentMessage(goal_id=goal_id, sender_task_id=sender_task_id,
                                   sender_role=sender_role, recipient=recipient, type=type_name,
                                   payload=payload, dedupe_key=dedupe)
                s.add(row)
                s.flush()
                return row.id
        except IntegrityError:
            with self.db.session() as s:
                existing = s.scalars(select(AgentMessage.id).where(
                    AgentMessage.goal_id == goal_id,
                    AgentMessage.dedupe_key == dedupe)).first()
            if existing is None:
                raise
            return existing

    def inbox(self, goal_id: int, role: str, type_name: str | None = None) -> list[AnyMessage]:
        with self.db.session() as s:
            q = select(AgentMessage).where(AgentMessage.goal_id == goal_id,
                                           AgentMessage.recipient.in_(("*", role)))
            if type_name:
                q = q.where(AgentMessage.type == type_name)
            rows = [(m.type, dict(m.payload)) for m in s.scalars(q.order_by(AgentMessage.id))]
        out: list[AnyMessage] = []
        for name, payload in rows:
            try:
                out.append(decode(name, payload))
            except MessageError:
                log.warning("ignored an invalid %s message in goal %s", name, goal_id)
                raise
        return out
