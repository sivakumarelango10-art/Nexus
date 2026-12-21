"""Goal types, replanning and the runtime factory.

Goals:
- `repo_review`: research → (analyst scan ∥ devops CI) → (architect ∥ security) → reviewer →
  documentation.
- `repair`: manager picks the finding → research → developer → tester → [manager replans:
  another developer/tester pair while attempts remain] → security → reviewer → devops →
  documentation.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from nexus.agents.messages import (
    PatchProposal,
    RepairStarted,
    ReviewVerdict,
    VerificationReport,
)
from nexus.agents.roles import AGENTS, REPAIR_FOLLOW_UP
from nexus.agents.runtime import AgentRuntime
from nexus.agents.store import AgentStore, ClaimedTask, GoalExists, TaskSpec
from nexus.config import Settings
from nexus.core.policy import WritePolicy
from nexus.db.models import AgentGoal, AgentTask
from nexus.db.session import Database

GOAL_KINDS = ("repo_review", "repair")
REPAIR_ATTEMPTS = 3
_RETRYABLE_REVIEW_CHECKS = frozenset({
    "no_suppression",
    "tests_intact",
    "meaningful",
    "not_duplicate",
    "size",
    "verified",
    "security",
})


def start_goal(settings: Settings, db: Database, kind: str, target: str, *,
               requested_by: str, params: dict[str, Any] | None = None,
               ai_calls: int | None = None, seconds: int | None = None) -> tuple[int, bool]:
    """Create a goal (or return the active one doing the same work). → (goal id, created)."""
    if kind not in GOAL_KINDS:
        raise ValueError(f"unknown goal kind {kind!r}; use one of {', '.join(GOAL_KINDS)}")
    policy = WritePolicy(settings, db)
    policy.check_scan_repo(target)
    if kind == "repair":
        policy.check_operation("propose_patch", target)
    params = dict(params or {})
    key = f"{kind}:{target.lower()}"
    budget = ai_calls if ai_calls is not None else (8 if kind == "repair" else 4)
    try:
        goal_id = AgentStore(db).create_goal(
            kind, target, params=params, plan=TaskSpec("manager", "plan", input={}),
            dedupe_key=key, requested_by=requested_by, ai_calls=budget,
            seconds=seconds or (3 * 3600 if kind == "repo_review" else 2 * 3600))
    except GoalExists as exists:
        return exists.goal_id, False
    return goal_id, True


def after_task(store: AgentStore, task: ClaimedTask, output: dict[str, Any], *,
               settings: Settings | None = None) -> None:
    """Manager replanning, run when a task succeeds."""
    if task.goal_kind != "repair":
        return
    if task.role == "reviewer" and task.step == "review_patch":
        if output.get("verdict") != "request_changes":
            return
        attempt = int(task.input.get("attempt", 1))
        if attempt >= REPAIR_ATTEMPTS:
            return
        failed = [str(x) for x in (output.get("failed") or [])]
        if not failed or any(name not in _RETRYABLE_REVIEW_CHECKS for name in failed):
            return
        proposals = [m for m in store.inbox(task.goal_id, "manager", "PatchProposal")
                     if isinstance(m, PatchProposal) and m.attempt == attempt]
        if proposals and (proposals[-1].blocked or proposals[-1].risk_tier == "critical"):
            return
        verdicts = [m for m in store.inbox(task.goal_id, "manager", "ReviewVerdict")
                    if isinstance(m, ReviewVerdict) and m.subject == "patch"]
        details = [
            f"{c.name}: {c.detail}"
            for c in (verdicts[-1].checks if verdicts else ())
            if c.blocking and not c.ok
        ]
        feedback = (
            "Independent reviewer rejected the previous patch — fix every item below "
            "without suppressing warnings or weakening tests: "
            + ("; ".join(details) if details else ", ".join(failed))
        )
        next_attempt = attempt + 1
        res = task.resources
        if not res:
            res = (f"clone:{task.goal_target.lower()}",) if task.goal_target else ()
        dev, test, sec, rev = store.add_chain(task.goal_id, [
            TaskSpec("developer", "patch", (task.id,),
                     {"attempt": next_attempt, "feedback": feedback},
                     resources=res, timeout_s=900),
            TaskSpec("tester", "verify", (-1,), {"attempt": next_attempt},
                     resources=res, timeout_s=3600),
            TaskSpec("security", "check_patch", (-1,), {"attempt": next_attempt}),
            TaskSpec("reviewer", "review_patch", (-1,), {"attempt": next_attempt}),
        ])
        store.repoint(task.goal_id, task.id, rev, keep=(dev, test, sec, rev))
        return
    if task.role != "tester":
        return
    if output.get("passed"):
        return
    attempt = int(task.input.get("attempt", 1))
    proposals = [m for m in store.inbox(task.goal_id, "manager", "PatchProposal")
                 if isinstance(m, PatchProposal) and m.attempt == attempt]
    blocked = bool(proposals and proposals[-1].blocked)
    reports = [m for m in store.inbox(task.goal_id, "manager", "VerificationReport")
               if isinstance(m, VerificationReport) and m.attempt == attempt]
    feedback = reports[-1].problems if reports else "verification failed"
    if not blocked and attempt < REPAIR_ATTEMPTS:
        dev, test = store.add_chain(task.goal_id, [
            TaskSpec("developer", "patch", (task.id,), {"attempt": attempt + 1,
                                                       "feedback": feedback},
                     resources=task.resources, timeout_s=900),
            TaskSpec("tester", "verify", (-1,), {"attempt": attempt + 1},
                     resources=task.resources, timeout_s=3600),
        ])
        store.repoint(task.goal_id, task.id, test, keep=(dev, test))
        return
    store.skip_waiting(task.goal_id, REPAIR_FOLLOW_UP,
                       "blocked: critical risk" if blocked else
                       f"no verified patch after {attempt} attempt(s)")
    if not blocked:
        from nexus.repair.service import RepairOutcome, give_up

        started = [m for m in store.inbox(task.goal_id, "manager", "RepairStarted")
                   if isinstance(m, RepairStarted)]
        if started:
            give_up(store.db, started[-1].repair_job_id, started[-1].finding_id, {},
                    feedback, RepairOutcome(started[-1].repair_job_id, "failed"),
                    settings=settings)


def goal_outcome(goal: Any, tasks: list[Any], status: str) -> tuple[str, dict[str, Any]]:
    """The goal's own result, for its summary (e.g. the repair's final state)."""
    extra: dict[str, Any] = {}
    by_step = {f"{t.role}.{t.step}": t for t in sorted(tasks, key=lambda t: t.id)}
    plan = by_step.get("manager.plan")
    if plan is not None and plan.output.get("status") in (
        "nothing_to_fix",
        "no_worthwhile_improvement",
    ):
        extra["result"] = plan.output["status"]
    route = by_step.get("devops.route")
    if route is not None and route.status == "succeeded":
        extra["result"] = route.output.get("status")
    elif goal.kind == "repair" and "result" not in extra:
        testers = [t for t in tasks if t.role == "tester" and t.status == "succeeded"]
        if testers and not testers[-1].output.get("passed"):
            extra["result"] = "no_verified_patch"
    doc = by_step.get("documentation.report") or by_step.get("documentation.record")
    if doc is not None and doc.output.get("path"):
        extra["report"] = doc.output["path"]
    review = by_step.get("reviewer.review_repository") or by_step.get("reviewer.review_patch")
    if review is not None and review.output.get("verdict"):
        extra["verdict"] = review.output["verdict"]
    return status, extra


def build_runtime(settings: Settings, db: Database, services: Any, **kwargs: Any) -> AgentRuntime:
    agents = kwargs.pop("agents", AGENTS)
    concurrency = kwargs.pop("concurrency", settings.agent_concurrency)
    def after(store: AgentStore, task: ClaimedTask, output: dict[str, Any]) -> None:
        after_task(store, task, output, settings=settings)

    return AgentRuntime(settings, db, agents, services=services, concurrency=concurrency,
                        after=after, outcome=goal_outcome, **kwargs)


def task_rows(db: Database, goal_id: int) -> list[dict[str, Any]]:
    with db.session() as s:
        return [{"id": t.id, "role": t.role, "step": t.step, "status": t.status,
                 "attempts": t.attempts, "depends_on": list(t.depends_on or []),
                 "error": t.error, "output": dict(t.output or {}),
                 "started_at": t.started_at.isoformat() if t.started_at else None,
                 "finished_at": t.finished_at.isoformat() if t.finished_at else None}
                for t in s.scalars(select(AgentTask).where(AgentTask.goal_id == goal_id)
                                   .order_by(AgentTask.id))]


def active_goal_count(db: Database) -> int:
    with db.session() as s:
        return len(list(s.scalars(select(AgentGoal.id).where(
            AgentGoal.status.in_(("planned", "running"))))))


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def agents_overview(db: Database) -> dict[str, Any]:
    """Each role's live state, from the task table (what the command centre shows)."""
    from nexus.agents.roles import AGENTS, ROLE_TITLES

    with db.session() as s:
        running = list(s.scalars(select(AgentTask).where(AgentTask.status == "running")
                                 .order_by(AgentTask.started_at)))
        goals = {g.id: g for g in s.scalars(select(AgentGoal).where(
            AgentGoal.id.in_({t.goal_id for t in running})))} if running else {}
        recent = list(s.scalars(select(AgentGoal).order_by(AgentGoal.id.desc()).limit(8)))
        done = dict(_role_counts(s))
        roles = []
        for role, agent in AGENTS.items():
            mine = [t for t in running if t.role == role]
            roles.append({
                "role": role, "title": ROLE_TITLES[role], "description": agent.description,
                "state": "working" if mine else "idle", "running": len(mine),
                "task": ({"id": mine[0].id, "step": mine[0].step, "goal_id": mine[0].goal_id,
                          "target": goals[mine[0].goal_id].target
                          if mine[0].goal_id in goals else None,
                          "since": _iso(mine[0].started_at)} if mine else None),
                "completed": int(done.get(role, 0))})
        return {
            "roles": roles,
            "active_goals": active_goal_count(db),
            "running_tasks": len(running),
            "goals": [goal_dict(g) for g in recent],
        }


def _role_counts(s: Any) -> list[tuple[str, int]]:
    from sqlalchemy import func

    return [(r, int(c)) for r, c in s.execute(select(AgentTask.role, func.count(AgentTask.id))
                                              .where(AgentTask.status == "succeeded")
                                              .group_by(AgentTask.role)).all()]


def goal_dict(g: AgentGoal) -> dict[str, Any]:
    return {"id": g.id, "kind": g.kind, "target": g.target, "status": g.status,
            "requested_by": g.requested_by, "ai_calls_used": g.ai_calls_used,
            "ai_calls_budget": g.ai_calls_budget, "summary": dict(g.summary or {}),
            "error": g.error, "created_at": _iso(g.created_at),
            "finished_at": _iso(g.finished_at), "cancel_requested": bool(g.cancel_requested)}


def goal_detail(db: Database, goal_id: int) -> dict[str, Any] | None:
    from nexus.db.models import AgentMessage

    with db.session() as s:
        goal = s.get(AgentGoal, goal_id)
        if goal is None:
            return None
        messages = [{"id": m.id, "type": m.type, "from": m.sender_role, "to": m.recipient,
                     "task_id": m.sender_task_id, "payload": dict(m.payload),
                     "created_at": _iso(m.created_at)}
                    for m in s.scalars(select(AgentMessage).where(
                        AgentMessage.goal_id == goal_id).order_by(AgentMessage.id))]
        out = goal_dict(goal)
    out["tasks"] = task_rows(db, goal_id)
    out["messages"] = messages
    return out
