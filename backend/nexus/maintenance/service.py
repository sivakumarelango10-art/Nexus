"""NEXUS's own problems: collect them, show them, and prepare a fix through the same pipeline
that repairs every other repository.

Preparing a fix starts a normal repair goal on NEXUS's own repository: a patch in an isolated
copy, verified in the Docker sandbox and reviewed. Nothing is pushed without the owner's
approval, the protected files are refused, and an accepted fix reaches this PC only as an
update the owner installs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.models import (
    AgentGoal,
    AgentMessage,
    AgentTask,
    RepairJob,
    Repository,
    SelfProblem,
    SystemState,
)
from nexus.db.session import Database
from nexus.maintenance.problems import protected, public_words, read_crashes
from nexus.redaction import redact

if TYPE_CHECKING:
    from nexus.repair.improvements import ImprovementCandidate

READ_KEY = "self_problems:read_until"
_IN_REVIEW = ("proposed", "branch_pushed", "awaiting_approval", "pr_opened", "uncertain")


class MaintenanceError(RuntimeError):
    pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class Maintenance:
    def __init__(self, settings: Settings, db: Database, *,
                 worker_launcher: Callable[[Settings, Database], int | None] | None = None
                 ) -> None:
        self.settings, self.db = settings, db
        self._worker_launcher = worker_launcher

    # ------------------------------------------------------------------ collect

    def collect(self) -> list[int]:
        """Read new crashes from the log. Returns the ids of problems never seen before."""
        with self.db.session() as s:
            mark = s.get(SystemState, READ_KEY)
            since = datetime.fromisoformat(mark.value) if mark is not None else None
        new, latest = [], since
        for crash in read_crashes(self.settings.log_dir, since):
            latest = crash.at if latest is None else max(latest, crash.at)
            with self.db.session() as s:
                row = s.scalars(select(SelfProblem).where(
                    SelfProblem.fingerprint == crash.fingerprint)).first()
                if row is None:
                    row = SelfProblem(fingerprint=crash.fingerprint, exception=crash.exception,
                                      path=crash.path, function=crash.function, line=crash.line,
                                      occurrences=0, first_seen_at=crash.at,
                                      last_seen_at=crash.at)
                    s.add(row)
                    s.flush()
                    new.append(row.id)
                row.occurrences += 1
                row.last_seen_at = max(row.last_seen_at, crash.at)
                row.line, row.frames = crash.line, list(crash.frames)
                row.message = redact(crash.message)
        if latest is not None and latest != since:
            with self.db.session() as s:
                mark = s.get(SystemState, READ_KEY)
                if mark is None:
                    s.add(SystemState(key=READ_KEY, value=latest.isoformat()))
                else:
                    mark.value = latest.isoformat()
        return new

    # ------------------------------------------------------------------ show

    def _state(self, s: Any, row: SelfProblem) -> dict[str, Any]:
        """Where this problem stands, read from the repair it started (never stored twice)."""
        reason = protected(row.path)
        out: dict[str, Any] = {"state": "open", "protected": reason, "repair": None}
        goal = s.get(AgentGoal, row.goal_id) if row.goal_id is not None else None
        if goal is not None:
            started = s.scalars(select(AgentMessage).where(
                AgentMessage.goal_id == goal.id, AgentMessage.type == "RepairStarted")).first()
            job = s.get(RepairJob, started.payload.get("repair_job_id")) if started else None
            plan = s.scalars(select(AgentTask).where(
                AgentTask.goal_id == goal.id, AgentTask.role == "manager")).first()
            why = goal.error or (plan is not None and (plan.output.get("reason") or plan.error))
            out["repair"] = {
                "goal_id": goal.id, "goal_status": goal.status,
                "job_id": job.id if job else None, "status": job.status if job else None,
                "explanation": job.explanation if job else None,
                "risk_tier": job.risk_tier if job else None,
                "files": sorted(job.patch) if job and job.patch else [],
                "diff": (job.diff or "")[:20_000] if job else "",
                "pr_url": job.pr_url if job else None,
                "problem": (job.error if job else None) or (redact(str(why)) if why else None)}
            if goal.status in ("planned", "running"):
                out["state"] = "working"
            elif job is not None and job.status in _IN_REVIEW:
                out["state"] = "prepared"
            elif job is not None and job.status == "merged":
                again = row.last_seen_at > job.updated_at
                out["state"] = "open" if again else "fixed"
            else:
                out["state"] = "not_fixed"
        if row.dismissed_at is not None and row.last_seen_at <= row.dismissed_at:
            out["state"] = "dismissed"
        return out

    def _view(self, s: Any, row: SelfProblem) -> dict[str, Any]:
        return {"id": row.id, "exception": row.exception, "message": row.message,
                "path": row.path, "line": row.line, "function": row.function,
                "frames": list(row.frames), "occurrences": row.occurrences,
                "first_seen_at": _iso(row.first_seen_at), "last_seen_at": _iso(row.last_seen_at),
                "dismissed_reason": row.dismissed_reason, **self._state(s, row)}

    def overview(self) -> dict[str, Any]:
        with self.db.session() as s:
            rows = s.scalars(select(SelfProblem).order_by(SelfProblem.last_seen_at.desc())
                             .limit(50))
            problems = [self._view(s, r) for r in rows]
        return {"mode": self.settings.self_repair, "repository": self.settings.self_full_name,
                "blocked": self.blocked(), "problems": problems}

    def _known(self) -> str | None:
        with self.db.session() as s:
            return s.scalars(select(Repository.full_name).where(
                func.lower(Repository.full_name) == self.settings.self_full_name.lower())).first()

    def blocked(self) -> str | None:
        """Why no fix can be prepared at all right now, or None."""
        if self.settings.stop_file.exists():
            return "emergency STOP is active"
        known = self._known()
        if known is None:
            return (f"{self.settings.self_full_name} is not in the inventory; run a discovery "
                    "first")
        try:
            policy = WritePolicy(self.settings, self.db)
            policy.check_scan_repo(known)
            policy.check_operation("propose_patch", known)
        except PolicyViolation as exc:
            return str(exc)
        return None

    # ------------------------------------------------------------------ act

    def prepare_fix(self, problem_id: int, *, requested_by: str) -> dict[str, Any]:
        """Start a repair goal for one problem. Raises when policy, STOP or a rule refuses."""
        from nexus.agents.workflows import start_goal
        from nexus.autonomy.control import spawn_worker
        from nexus.orchestrator.queue import JobQueue

        with self.db.session() as s:
            row = s.get(SelfProblem, problem_id)
            if row is None:
                raise MaintenanceError("no such problem")
            state = self._state(s, row)
        if state["protected"]:
            raise MaintenanceError("NEXUS may not change this file itself: "
                                   f"{state['protected']}")
        if state["state"] in ("working", "prepared", "fixed"):
            raise MaintenanceError({"working": "a fix is already being prepared",
                                    "prepared": "a fix is already waiting for you",
                                    "fixed": "this is already fixed"}[state["state"]])
        reason, known = self.blocked(), self._known()
        if reason or known is None:
            raise MaintenanceError(reason or "NEXUS is not in the inventory")
        try:
            goal_id, created = start_goal(self.settings, self.db, "repair", known,
                                          requested_by=requested_by,
                                          params={"self_problem": problem_id})
        except PolicyViolation as exc:
            raise MaintenanceError(str(exc)) from None
        if not created:
            raise MaintenanceError(f"another repair of {known} is running (goal #{goal_id})")
        with self.db.session() as s:
            s.get_one(SelfProblem, problem_id).goal_id = goal_id
            audit.append(s, requested_by, "self_repair.requested", known,
                         {"problem": problem_id, "goal": goal_id})
        job_id = JobQueue(self.db, settings=self.settings).enqueue("agents", priority=40,
                                                                   max_attempts=2)
        pid = (self._worker_launcher or spawn_worker)(self.settings, self.db)
        return {"goal_id": goal_id, "job_id": job_id, "worker_started": pid is not None}

    def dismiss(self, problem_id: int, reason: str, *, by: str) -> None:
        reason = redact(reason.strip())
        if len(reason) < 5:
            raise MaintenanceError("a reason of at least 5 characters is required")
        with self.db.session() as s:
            row = s.get(SelfProblem, problem_id)
            if row is None:
                raise MaintenanceError("no such problem")
            row.dismissed_at, row.dismissed_reason = datetime.now(UTC), reason[:300]
            audit.append(s, by, "self_problem.dismissed", self.settings.self_full_name,
                         {"problem": problem_id, "reason": reason[:300]})


def candidate_for(db: Database, problem_id: int, root: Path) -> ImprovementCandidate:
    """The repair task for one problem, in words that are already public (see public_words)."""
    from nexus.repair.improvements import ImprovementCandidate, make_subject_key

    with db.session() as s:
        row = s.get(SelfProblem, problem_id)
        if row is None:
            raise MaintenanceError("no such problem")
        s.expunge(row)
    reason = protected(row.path)
    if reason:
        raise MaintenanceError(f"NEXUS may not change this file itself: {reason}")
    target = root / row.path
    if not target.is_file() or target.is_symlink():
        raise MaintenanceError(f"{row.path} no longer exists in the newest version")
    source = target.read_text(encoding="utf-8", errors="replace")
    if row.function not in source and row.function != "<module>":
        raise MaintenanceError(f"{row.function} no longer exists in {row.path}; the newest "
                               "version may already be fixed")
    said = public_words(row.message, source)
    steps = " -> ".join(f"{f['function']} ({f['path']}:{f['line']})" for f in row.frames
                        if (root / f["path"]).is_file())
    title = f"Fix {row.exception} raised in {row.function}"[:120]
    tests = [p.relative_to(root).as_posix() for p in sorted((root / "tests" / "unit").glob(
        f"test_*{target.stem}*.py"))[:1]]
    return ImprovementCandidate(
        actionable=True, category="reliability", title=title, target_path=row.path,
        expected_benefit=f"NEXUS no longer stops with {row.exception} in {row.function}.",
        scope_paths=(row.path, *tests),
        rationale=(f"This crash was recorded {row.occurrences} time(s) at runtime: "
                   f"{row.exception}: {said or '…'}. Call path: {steps}. Fix the cause; do not "
                   "hide the error with a broad except. Add a test when the test file is given."),
        subject_key=make_subject_key("reliability", row.path, title))
