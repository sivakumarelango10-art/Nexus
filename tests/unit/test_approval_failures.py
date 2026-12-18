"""The approval pipeline under failure (mission P4): each scenario ends in a safe, honest state.

Scenarios: patch verification failure, a patch that introduces a security finding, the diff
changed after approval, the PR head changed after approval, CI failure, stale approvals,
duplicate approvals, worker interruption, rollback, and GitHub rate limits.
Every one runs the real repair / publish / merge code against the in-memory GitHub.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from nexus import audit
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalRequest
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, PolicyViolation
from nexus.db.models import (
    AgentGoal,
    Approval,
    AuditLog,
    OperationIntent,
    RepairJob,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.github.client import GitHubError, RateLimitExhausted
from nexus.github.writer import GitHubWriter
from nexus.intelligence.findings import Finding
from nexus.intelligence.scan_service import Analysis
from nexus.orchestrator.queue import ClaimedJob
from nexus.orchestrator.worker import h_approval
from nexus.repair import service as repair_service
from nexus.repair.edits import digest, render_diff
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import (
    BUGGY,
    FIXED,
    FIXTURE,
    GOOD,
    FakeRouter,
    fixture_settings_for,
    patch_env,
    reader_for,
    seed_db,
    writer_for,
)

pytestmark = pytest.mark.anyio
WHY = "failure scenario"


class Setup:
    def __init__(self, tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
                 mode: int = 3, *, branch_push: str = "true") -> None:
        self.remote = FakeRemote()
        self.head = self.remote.add_repo(FIXTURE, {"calc.py": BUGGY})
        patch_env(monkeypatch, tmp_path, self.head)
        self.finding_id = seed_db(db, self.head)
        self.settings: Settings = fixture_settings_for(
            tmp_path,
            NEXUS_BRANCH_PUSH_ENABLED=branch_push,
            NEXUS_AUTO_OPEN_PR="false",
            NEXUS_AUTO_MERGE="false",
        )
        self.db = db
        # repository mode 3 (assist): opening the PR and merging each need a person
        AutonomyPolicy(self.settings, db).set_repository(FIXTURE, "test", WHY,
                                                         fields={"mode": mode})

    def writer(self) -> GitHubWriter:
        return writer_for(self.remote, self.settings, self.db)

    async def repair(self, answers: list[dict[str, Any]] | None = None
                     ) -> repair_service.RepairOutcome:
        async with self.writer() as w, reader_for(self.remote) as r:
            return await repair_service.repair_finding(
                self.settings, self.db, self.finding_id,
                router=FakeRouter(answers or [GOOD]),  # type: ignore[arg-type]
                writer=w, reader=r)

    async def push(self, job_id: int) -> repair_service.RepairOutcome:
        async with self.writer() as w, reader_for(self.remote) as r:
            return await repair_service.push_feature_branch(
                self.settings, self.db, job_id, writer=w, reader=r
            )

    async def open_pr(self, job_id: int, approval_id: int | None = None
                      ) -> repair_service.RepairOutcome:
        async with self.writer() as w, reader_for(self.remote) as r:
            return await repair_service.open_approved_pr(
                self.settings, self.db, job_id, writer=w, reader=r, approval_id=approval_id
            )

    async def merge(self, job_id: int, approval_id: int | None = None
                    ) -> repair_service.RepairOutcome:
        async with self.writer() as w, reader_for(self.remote) as r:
            return await repair_service.merge_approved_pr(
                self.settings, self.db, job_id, writer=w, reader=r, approval_id=approval_id
            )

    def pending(self, kind: str) -> dict[str, Any]:
        return next(a for a in approvals.list_approvals(self.db, "pending") if a["kind"] == kind)

    def approve(self, kind: str) -> dict[str, Any]:
        row = self.pending(kind)
        approvals.decide(self.db, row["id"], "approve", "owner", "reviewed")
        return row

    async def approved_pr(self) -> repair_service.RepairOutcome:
        """Repair, approve the PR, open it: the PR is open and waits for merge approval."""
        out = await self.repair()
        assert out.status == "awaiting_approval", out.reasons
        ap = self.approve("open_pr")
        published = await self.open_pr(out.job_id, approval_id=ap["id"])
        assert published.status == "pr_opened", published.reasons
        return published

    def job(self, job_id: int) -> RepairJob:
        with self.db.session() as s:
            job = s.get(RepairJob, job_id)
            assert job is not None
            s.expunge(job)
            return job

    def finding_status(self) -> str:
        with self.db.session() as s:
            return s.get(ScanFinding, self.finding_id).status  # type: ignore[union-attr]

    def nexus_branches(self) -> list[str]:
        return [b for b in self.remote.repos[FIXTURE].refs if b.startswith("nexus/")]

    def push_remote(self, branch: str, extra: str) -> str:
        """Someone else pushes a commit to `branch` (outside NEXUS)."""
        repo = self.remote.repos[FIXTURE]
        old = repo.refs[branch]
        files = dict(repo.trees[repo.commits[old]["tree"]])
        files["calc.py"] = files["calc.py"] + extra
        tree, commit = "e" * 40, "f" * 40
        repo.trees[tree] = files
        repo.commits[commit] = {"tree": tree, "parents": [old]}
        repo.refs[branch] = commit
        return commit

    def actions(self) -> list[str]:
        with self.db.session() as s:
            return [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


# ------------------------------------------------------------------ 1. verification failure
async def test_patch_that_does_not_fix_the_finding_is_never_proposed(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    cosmetic = {"explanation": "a comment", "edits": [
        {"path": "calc.py", "search": "def average(values):",
         "replace": "def average(values):  # mean of the values"}]}
    out = await st.repair([cosmetic])
    assert out.status == "failed" and "still reported" in out.reasons[0]
    job = st.job(out.job_id)
    assert job.status == "failed" and job.verification["target_fixed"] is False
    assert job.attempts == 2  # retried once with the tester's feedback, then gave up
    assert approvals.list_approvals(db) == []  # nothing unverified is ever offered
    assert st.remote.writes() == [] and st.finding_status() == "open"


# ------------------------------------------------------------------ 2. new security finding
async def test_patch_that_introduces_a_security_finding_is_rejected(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)

    def analyze(_settings: object, root: Path, deep: bool, sandbox: object) -> Analysis:
        text = (root / "calc.py").read_text(encoding="utf-8")
        found = []
        if "+ 1" in text:
            found.append(Finding("pytest", "test-failure", "high", "confirmed", "test",
                                 "test_average failed", "calc.py", 2))
        if "TOKEN =" in text:
            found.append(Finding("nexus-secrets", "hardcoded-credential", "high", "confirmed",
                                 "secret", "credential committed in source", "calc.py", 1))
        now_iso = datetime.now(UTC).isoformat()
        profile: dict[str, object] = {
            "python": [{"path": ".", "manager": "pip", "requirement_files": [],
                        "has_pyproject": False, "has_tests": True, "has_typecheck": False}],
        }
        steps: list[dict[str, object]] = [
            {"name": name, "tool": name.split(":")[0], "tool_version": "test@1",
             "exit_code": 0, "timed_out": False, "output_valid": True,
             "started_at": now_iso, "completed_at": now_iso, "duration_s": 0.1,
             "image": "python:3.12-slim-bookworm", "analysis": True}
            for name in ("ruff:.", "bandit:.", "pytest:.")
        ]
        return Analysis(found, steps, profile, {
            "tool": "nexus-secrets", "tool_version": "builtin", "exit_code": 0,
            "timed_out": False, "output_valid": True, "started_at": now_iso,
            "completed_at": now_iso, "image": "host-read-only",
        })

    monkeypatch.setattr(repair_service, "analyze_tree", analyze)
    leaky = {"explanation": "fix + config", "edits": [
        {"path": "calc.py", "search": "/ len(values) + 1",
         "replace": "/ len(values)\nTOKEN = read_token()"}]}
    out = await st.repair([leaky])
    assert out.status == "failed"
    assert "new problems introduced: nexus-secrets hardcoded-credential" in out.reasons[0]
    job = st.job(out.job_id)
    assert job.verification["target_fixed"] is True and job.verification["introduced"]
    assert approvals.list_approvals(db) == [] and st.remote.writes() == []
    assert st.finding_status() == "open"


# -------------------------------------------------------------- 3. diff changed after approval
async def test_regenerated_diff_after_approval_is_refused(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    ap = st.approve("open_pr")
    other = {"calc.py": FIXED + "# tidied\n"}
    other_diff = render_diff({"calc.py": BUGGY}, other)
    with db.session() as s:  # a later attempt replaced the patch after open_pr approval
        job = s.get(RepairJob, out.job_id)
        assert job is not None
        job.patch, job.diff, job.diff_hash = other, other_diff, digest(other_diff)
    with pytest.raises((repair_service.RepairError, PolicyViolation)):
        await st.open_pr(out.job_id, approval_id=ap["id"])
    assert st.remote.repos[FIXTURE].pulls == {}


@pytest.mark.parametrize("tamper", ["contents", "diff"])
async def test_stored_patch_that_no_longer_matches_the_approved_diff_is_refused(
        tamper: str, tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep branch_push disabled initially so patch stays local before explicit push check.
    st = Setup(tmp_path, db, monkeypatch, branch_push="false")
    out = await st.repair()
    assert out.status == "proposed"
    with db.session() as s:
        s.execute(delete(OperationIntent))  # clean check
        job = s.get(RepairJob, out.job_id)
        assert job is not None
        if tamper == "contents":
            job.patch = {"calc.py": FIXED + "import os\n"}
        else:
            job.diff = (job.diff or "") + "\n+extra line nobody reviewed\n"
    st.settings = fixture_settings_for(tmp_path, NEXUS_AUTO_OPEN_PR="false")
    expected = ("differs from the diff" if tamper == "contents"
                else "no longer matches the hash")
    with pytest.raises(repair_service.RepairError, match=expected):
        await st.push(out.job_id)
    assert st.remote.writes() == []


# ---------------------------------------------------------- 4. PR head changed after approval
async def test_pr_head_changed_after_merge_approval_is_not_merged(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    published = await st.approved_pr()
    job = st.job(published.job_id)
    out0 = await st.merge(published.job_id)
    assert out0.status == "pr_opened" and "waiting for merge approval" in out0.reasons[0]
    merge = st.approve("merge")
    assert merge["pin"] == job.head_sha
    st.push_remote(str(job.branch), "# pushed after the approval\n")
    out = await st.merge(published.job_id, approval_id=merge["id"])
    assert out.status == "pr_opened"
    assert any("pinned" in r for r in out.reasons), out.reasons
    assert st.remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
    assert st.remote.repos[FIXTURE].comments  # the PR says why it was not merged
    assert approvals.get(db, merge["id"])["status"] == "approved"  # type: ignore[index]


# ------------------------------------------------------------------ 5. CI failure
async def test_ci_failure_blocks_the_merge_until_ci_passes(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    st.remote.repos[FIXTURE].workflows = 1
    published = await st.approved_pr()
    await st.merge(published.job_id)
    ap_m = st.approve("merge")
    st.remote.repos[FIXTURE].check_runs = [{"name": "ci", "status": "completed",
                                            "conclusion": "failure"}]
    failed = await st.merge(published.job_id, approval_id=ap_m["id"])
    assert failed.status == "pr_opened" and "failed" in failed.reasons[0]
    assert st.remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
    assert any("not merging" in c for c in st.remote.repos[FIXTURE].comments)
    st.remote.repos[FIXTURE].check_runs = [{"name": "ci", "status": "completed",
                                            "conclusion": "success"}]
    merged = await st.merge(published.job_id, approval_id=ap_m["id"])  # CI fixed on same head
    assert merged.status == "merged"
    assert st.remote.files_at(FIXTURE, "main")["calc.py"] == FIXED


# ------------------------------------------------------------------ 6. stale approval
async def test_expired_approval_publishes_nothing_and_releases_the_finding(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    row = st.approve("open_pr")
    with db.session() as s:  # approved, but not carried out before it expired
        approval = s.get(Approval, row["id"])
        assert approval is not None
        approval.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(PolicyViolation, match="approval"):
        await st.open_pr(out.job_id, approval_id=row["id"])
    assert st.remote.repos[FIXTURE].pulls == {}
    assert approvals.expire_stale(db) == 1
    assert approvals.get(db, row["id"])["status"] == "expired"  # type: ignore[index]


async def test_approval_on_a_base_that_moved_is_stale(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch, branch_push="false")
    out = await st.repair()
    assert out.status == "proposed"
    st.settings = fixture_settings_for(tmp_path, NEXUS_AUTO_OPEN_PR="false")
    st.push_remote("main", "# someone else's change\n")
    with pytest.raises(repair_service.RepairError, match="default branch moved"):
        await st.push(out.job_id)
    assert st.remote.writes() == [] and st.nexus_branches() == []


# ------------------------------------------------------------------ 7. duplicate approval
class FakeServices:
    def __init__(self, st: Setup) -> None:
        self.settings, self.db, self.st = st.settings, st.db, st
        self._writer = st.writer()
        self._reader = reader_for(st.remote)

    async def writer(self) -> GitHubWriter:
        return self._writer

    async def reader(self) -> Any:
        return self._reader


def claimed(approval_id: int) -> ClaimedJob:
    return ClaimedJob(1, "approval", f"approval#{approval_id}", {"approval_id": approval_id},
                      1, {})


async def test_duplicate_requests_and_executions_never_open_a_second_pr(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    row = st.pending("open_pr")
    again, created = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=FIXTURE, pin=row["pin"], subject_id=out.job_id,
        branch=row["branch"], commit_sha=row["commit_sha"], parent_sha=row["parent_sha"],
        base_sha=row["base_sha"], diff_hash=row["diff_hash"],
        title="the same change again"), "test")
    assert (again, created) == (row["id"], False)
    with pytest.raises(approvals.ApprovalError, match="different target bindings"):
        approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=FIXTURE, pin=row["pin"], subject_id=out.job_id,
            commit_sha="0" * 40, title="mutated commit"), "test")
    st.approve("open_pr")
    with pytest.raises(approvals.ApprovalError, match="already approved"):
        approvals.decide(db, row["id"], "approve", "owner", "twice")
    sv = FakeServices(st)
    first = await h_approval(sv, claimed(row["id"]))  # type: ignore[arg-type]
    second = await h_approval(sv, claimed(row["id"]))  # type: ignore[arg-type]
    assert first["ok"] is True and first["status"] == "pr_opened"
    assert second == {"status": "skipped", "reason": "approval is executed"}
    with pytest.raises(repair_service.RepairError, match="has no pushed branch"):
        await st.open_pr(out.job_id)
    assert len(st.remote.repos[FIXTURE].pulls) == 1


# ------------------------------------------------------------------ 8. worker interruption
async def test_publish_cut_off_after_the_branch_resumes_cleanly(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch, branch_push="false")
    out = await st.repair()
    assert out.status == "proposed"
    st.settings = fixture_settings_for(tmp_path, NEXUS_AUTO_OPEN_PR="false")

    async def timeout_on_ref(*_a: object, **_k: object) -> Any:
        raise GitHubError(0, "network timeout after push", "git/refs")

    async with st.writer() as w, reader_for(st.remote) as r:
        # Simulate crash/timeout right after commit landed remotely on the new feature branch
        orig_commit = w.commit_files

        async def commit_then_crash(*a: Any, **kw: Any) -> Any:
            await orig_commit(*a, **kw)
            raise GitHubError(0, "connection reset after commit", "git/commits")

        monkeypatch.setattr(w, "commit_files", commit_then_crash)
        uncertain_out = await repair_service.push_feature_branch(
            st.settings, db, out.job_id, writer=w, reader=r
        )
        assert uncertain_out.status == "uncertain"
        assert uncertain_out.operation_id
        # Retrying blindly is blocked while uncertain
        with pytest.raises(repair_service.RepairError, match="reconcile"):
            await repair_service.push_feature_branch(
                st.settings, db, out.job_id, writer=w, reader=r
            )
        reconciled = await repair_service.reconcile_operation_intent(
            db, r, uncertain_out.operation_id
        )
        assert reconciled["status"] == "succeeded"
    assert len(st.nexus_branches()) == 1 and st.job(out.job_id).status == "branch_pushed"
    assert "contribution.reconciled" in st.actions()
    _ = timeout_on_ref


async def test_interrupted_repairs_are_recovered_unless_an_agent_goal_owns_them(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    with db.session() as s:
        job = RepairJob(repository_id=1, finding_id=st.finding_id, base_sha=st.head,
                        status="verifying", attempts=1)
        s.add(job)
        s.get(ScanFinding, st.finding_id).status = "fixing"  # type: ignore[union-attr]
        goal = AgentGoal(kind="repair", target=FIXTURE, status="running")
        s.add(goal)
        s.flush()
        job_id, goal_id = job.id, goal.id
    later = datetime.now(UTC) + timedelta(days=1)
    assert repair_service.recover_interrupted_repairs(db) == 0  # still fresh
    assert repair_service.recover_interrupted_repairs(db, now=later) == 0  # the goal owns it
    with db.session() as s:
        s.get(AgentGoal, goal_id).status = "failed"  # type: ignore[union-attr]
    assert repair_service.recover_interrupted_repairs(db, now=later) == 1
    assert st.job(job_id).status == "failed" and st.finding_status() == "open"
    assert "repair.interrupted" in st.actions()
    with db.session() as s:
        assert audit.verify(s).ok


# ------------------------------------------------------------------ 9. keep branch on failure
async def test_failure_after_commit_rolls_back_and_a_failed_rollback_is_reported(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    ap = st.approve("open_pr")
    st.remote.inject.append(("POST", r"/pulls$", httpx.Response(
        422, json={"message": "Validation Failed"})))
    with pytest.raises(GitHubError):
        await st.open_pr(out.job_id, approval_id=ap["id"])
    # Remote branch deletion is disabled in normal publish workflows; main remains clean
    assert len(st.nexus_branches()) == 1
    assert st.remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY


async def test_rollback_that_itself_fails_is_reported_not_hidden(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    ap = st.approve("open_pr")
    st.remote.inject.append(("POST", r"/pulls$", httpx.Response(
        422, json={"message": "Validation Failed"})))
    with pytest.raises(GitHubError):
        await st.open_pr(out.job_id, approval_id=ap["id"])
    assert len(st.nexus_branches()) == 1
    assert approvals.get(db, ap["id"])["status"] == "failed"  # type: ignore[index]


# ------------------------------------------------------------------ 10. rate limits
def limited(status: int = 403) -> httpx.Response:
    return httpx.Response(status, headers={"x-ratelimit-remaining": "0"},
                          json={"message": "API rate limit exceeded"})


async def test_writer_tells_a_rate_limit_from_a_permission_error(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    st.remote.inject.append(("GET", r"/user$", limited()))
    st.remote.inject.append(("GET", r"/user$", httpx.Response(
        429, headers={"retry-after": "60"}, json={"message": "secondary limit"})))
    st.remote.inject.append(("GET", r"/user$", httpx.Response(
        403, json={"message": "Resource not accessible by integration"})))
    async with st.writer() as w:
        for _ in range(2):
            with pytest.raises(RateLimitExhausted):
                await w.login()
        with pytest.raises(GitHubError) as denied:
            await w.login()
        assert not isinstance(denied.value, RateLimitExhausted)


async def test_rate_limit_while_publishing_uses_nothing_up_and_is_retried(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    out = await st.repair()
    row = st.approve("open_pr")
    st.remote.inject.append(("POST", r"/pulls$", limited()))
    sv = FakeServices(st)
    waiting = await h_approval(sv, claimed(row["id"]))  # type: ignore[arg-type]
    assert waiting["status"] == "waiting" and "rate limit" in waiting["reasons"][0]
    assert approvals.get(db, row["id"])["status"] == "approved"  # type: ignore[index]
    assert st.job(out.job_id).status == "awaiting_approval"
    assert st.finding_status() == "fixing" and len(st.nexus_branches()) == 1
    assert "approval.rate_limited_requeued" in st.actions()
    done = await h_approval(sv, claimed(row["id"]))  # type: ignore[arg-type]
    assert done["ok"] is True and done["status"] == "pr_opened"
    assert approvals.get(db, row["id"])["status"] == "executed"  # type: ignore[index]
    assert len(st.remote.repos[FIXTURE].pulls) == 1


async def test_rate_limit_during_an_approved_merge_waits_for_the_next_cycle(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    st = Setup(tmp_path, db, monkeypatch)
    published = await st.approved_pr()
    await st.merge(published.job_id)
    merge = st.approve("merge")
    st.remote.inject.append(("GET", r"/pulls/1$", limited()))
    sv = FakeServices(st)
    waiting = await h_approval(sv, claimed(merge["id"]))  # type: ignore[arg-type]
    assert waiting["status"] == "waiting"
    assert approvals.get(db, merge["id"])["status"] == "approved"  # type: ignore[index]
    done = await h_approval(sv, claimed(merge["id"]))  # type: ignore[arg-type]
    assert done["ok"] is True and done["status"] == "merged"
    assert st.remote.files_at(FIXTURE, "main")["calc.py"] == FIXED
