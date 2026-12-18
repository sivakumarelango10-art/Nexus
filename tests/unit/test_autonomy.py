"""Autonomy modes, repository policies, hard rules, approvals and the kill switch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from nexus import audit
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.autonomy.control import kill_switch
from nexus.core.policy import AutonomyError, AutonomyPolicy, PolicyViolation, WritePolicy
from nexus.core.policy.autonomy import MODE_DEFAULTS
from nexus.db.models import AgentGoal, Approval, AuditLog, Job, RepairJob, Repository, ScanFinding
from nexus.db.session import Database
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import plan_daily_cycle
from nexus.repair import service as repair_service
from nexus.repair.fixture import next_fixable
from tests.conftest import OWNER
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
    settings_for,
    writer_for,
)

REAL = f"{OWNER}/production-app"
WHY = "testing the policy"


def policy_for(tmp_path: Path, db: Database, **env: str) -> AutonomyPolicy:
    return AutonomyPolicy(settings_for(tmp_path, **env), db)


def fixture_policy_for(tmp_path: Path, db: Database, **env: str) -> AutonomyPolicy:
    return AutonomyPolicy(fixture_settings_for(tmp_path, **env), db)


def add_repo(db: Database, full: str, rid: int = 7, **kw: object) -> None:
    with db.session() as s:
        s.add(Repository(id=rid, full_name=full, name=full.split("/")[1], owner=OWNER,
                         html_url="https://x", visibility="private", is_private=True,
                         is_fork=False, is_archived=bool(kw.get("archived", False)),
                         default_branch="main"))


# ------------------------------------------------------------------ evaluation
def test_mode_matrix_is_monotonic() -> None:
    order = ("deny", "approval", "allow")
    for mode in range(1, 5):
        for op, perm in MODE_DEFAULTS[mode].items():
            assert order.index(MODE_DEFAULTS[mode + 1][op]) >= order.index(perm), (mode, op)


def test_defaults_real_repo_analyze_fixture_full(tmp_path: Path, db: Database) -> None:
    # With fail-closed defaults, even fixture stays at default analyze mode
    default_pol = policy_for(tmp_path, db)
    assert default_pol.effective(FIXTURE).mode == 2
    assert default_pol.effective(FIXTURE).permission("branch_push") == "deny"

    pol = fixture_policy_for(tmp_path, db)
    real = pol.effective(REAL)
    assert (real.mode, real.source) == (2, "default")
    assert real.permission("scan") == "allow" and real.permission("ai_analysis") == "allow"
    assert real.permission("propose_patch") == "deny" and real.permission("open_pr") == "deny"
    fixture = pol.effective(FIXTURE)
    assert (fixture.mode, fixture.source) == (5, "fixture")
    assert fixture.permission("branch_push") == "allow"
    assert fixture.permission("open_pr") == "allow" and fixture.permission("merge") == "allow"


def test_global_limit_caps_every_repository(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db, NEXUS_AUTONOMY_MODE="3")
    fixture = pol.effective(FIXTURE)
    assert fixture.mode == 3 and fixture.permission("merge") == "approval"
    assert any("global limit" in r for r in fixture.operations["merge"].reasons)
    pol.set_repository(REAL, "test", WHY, fields={"mode": 5})
    assert pol.effective(REAL).mode == 3  # a repository policy never exceeds the global limit


def test_repository_overrides_only_tighten(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db)
    pol.set_repository(FIXTURE, "test", WHY,
                       fields={"operations": {"merge": "deny", "open_pr": "allow"}})
    eff = pol.effective(FIXTURE)
    assert eff.permission("merge") == "deny"
    assert eff.permission("open_pr") == "allow"
    assert eff.stored is not None and eff.stored["operations"] == {"merge": "deny"}
    pol.set_global("test", WHY, operations={"open_pr": "approval"})
    assert pol.effective(FIXTURE).permission("open_pr") == "approval"
    pol.set_repository(FIXTURE, "test", WHY, fields={"mode": 1})
    assert pol.effective(FIXTURE).permission("open_pr") == "deny"


def test_hard_rules_cannot_be_loosened(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db, NEXUS_WRITE_ALLOWLIST="production-app")
    pol.set_repository(REAL, "test", WHY, fields={"mode": 5})
    eff = pol.effective(REAL)
    assert eff.write_authorized and eff.permission("branch_push") == "allow"
    assert eff.permission("open_pr") == "approval"  # real repo PRs always need human approval
    assert eff.permission("merge") == "approval"  # real repo merges always need human approval
    other = pol.effective(f"{OWNER}/not-allowlisted")
    pol.set_repository(other.full_name, "test", WHY, fields={"mode": 5})
    other = pol.effective(other.full_name)
    assert other.permission("open_pr") == "deny" and other.permission("merge") == "deny"
    assert other.permission("propose_patch") == "allow"  # local proposals stay possible
    assert pol.effective("someone-else/repo").permission("open_pr") == "deny"
    assert pol.global_operation("create_repo").permission == "approval"
    pol.set_global("test", WHY, mode=5)
    assert pol.global_operation("create_repo").permission == "approval"


def test_archived_repository_is_never_written(tmp_path: Path, db: Database) -> None:
    add_repo(db, FIXTURE, archived=True)
    eff = policy_for(tmp_path, db).effective(FIXTURE)
    assert eff.permission("propose_patch") == "deny" and eff.permission("open_pr") == "deny"
    assert eff.permission("scan") == "allow"


def test_emergency_stop_denies_every_side_effect(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db)
    pol.settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    pol.settings.stop_file.write_text("stop", encoding="utf-8")
    eff = pol.effective(FIXTURE)
    assert {op: d.permission for op, d in eff.operations.items()} == {
        "scan": "deny", "ai_analysis": "deny", "propose_patch": "deny",
        "branch_push": "deny", "open_pr": "deny", "merge": "deny"}
    assert pol.global_operation("create_repo").permission == "deny"


def test_auto_merge_false_turns_merges_into_approvals(tmp_path: Path, db: Database) -> None:
    eff = fixture_policy_for(tmp_path, db, NEXUS_AUTO_MERGE="false").effective(FIXTURE)
    assert eff.permission("merge") == "approval"


def test_validation_and_reasons(tmp_path: Path, db: Database) -> None:
    pol = policy_for(tmp_path, db)
    bad: list[tuple[dict[str, object], str]] = [
        ({"mode": 9}, "mode"), ({"operations": {"teleport": "deny"}}, "unknown operation"),
        ({"operations": {"merge": "maybe"}}, "permission"), ({"max_risk": "high"}, "max_risk"),
        ({"max_files": 500}, "max_files"), ({"repair_categories": ["magic"]}, "categories"),
        ({"rollback": "force_push"}, "rollback"), ({"colour": "red"}, "unknown policy field")]
    for fields, match in bad:
        with pytest.raises(AutonomyError, match=match):
            pol.set_repository(REAL, "test", WHY, fields=fields)
    with pytest.raises(AutonomyError, match="reason"):
        pol.set_repository(REAL, "test", "no", fields={"mode": 3})
    with pytest.raises(AutonomyError, match="reason"):
        pol.set_global("test", "", mode=3)
    with pytest.raises(AutonomyError, match="owner/name"):
        pol.set_repository("just-a-name", "test", WHY, fields={"mode": 3})


def test_changes_are_audited_and_reset_works(tmp_path: Path, db: Database) -> None:
    pol = policy_for(tmp_path, db)
    pol.set_global("dashboard", "lower the limit tonight", mode=3, default_mode=1)
    pol.set_repository(REAL, "cli", "trial run on one repo", fields={"mode": 3})
    assert pol.effective(REAL).mode == 3
    assert pol.reset_repository(REAL, "cli", "trial is over") is True
    assert pol.effective(REAL).mode == 1 and pol.effective(REAL).source == "default"
    assert pol.reset_repository(REAL, "cli", "nothing to reset") is False
    with db.session() as s:
        actions = [a for a in s.scalars(select(AuditLog.action).order_by(AuditLog.id))]
        entry = s.scalars(select(AuditLog).where(
            AuditLog.action == "autonomy.global_changed")).one()
        assert entry.details["changes"]["mode"] == [5, 3]
        assert entry.details["reason"] == "lower the limit tonight"
        assert audit.verify(s).ok
    assert actions == ["autonomy.global_changed", "autonomy.repo_policy_changed",
                       "autonomy.repo_policy_reset"]


def test_decide_publish_conditions(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db)
    ok = pol.decide_publish(FIXTURE, category="test", risk_tier="low", files=1, lines=2)
    assert ok.permission == "allow"
    cases = [({"category": "security"}, "category"), ({"risk_tier": "medium"}, "risk medium"),
             ({"files": 4}, "files changed"), ({"lines": 61}, "lines changed")]
    for change, why in cases:
        args = {"category": "test", "risk_tier": "low", "files": 1, "lines": 2, **change}
        d = pol.decide_publish(FIXTURE, **args)  # type: ignore[arg-type]
        assert d.permission == "approval" and why in " ".join(d.reasons), (change, d.reasons)
    assert pol.decide_publish(FIXTURE, category="test", risk_tier="critical", files=1,
                              lines=1).permission == "deny"
    pol.set_repository(FIXTURE, "test", WHY, fields={"repair_categories": ["security"],
                                                       "max_risk": "medium"})
    assert pol.decide_publish(FIXTURE, category="security", risk_tier="medium", files=1,
                              lines=1).permission == "allow"


def test_daily_pr_limit_per_repository(tmp_path: Path, db: Database) -> None:
    pol = fixture_policy_for(tmp_path, db)
    with db.session() as s:
        audit.append(s, "github-writer", "github.pr_opened", FIXTURE, {"number": 1})
    d = pol.decide_publish(FIXTURE, category="test", risk_tier="low", files=1, lines=1)
    assert d.permission == "approval" and "daily pull-request limit" in d.reasons[-1]


# ------------------------------------------------------------------ approvals
def _request(db: Database, pin: str = "p1", key: str = "fp1") -> int:
    approval_id, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=FIXTURE, pin=pin, subject_key=key, title="Open a PR"), "test")
    return approval_id


def test_approval_lifecycle_and_pinning(tmp_path: Path, db: Database) -> None:
    pol = policy_for(tmp_path, db)
    first = _request(db)
    assert _request(db) == first  # identical request is reused
    with pytest.raises(ApprovalError, match="reason"):
        approvals.decide(db, first, "approve", "test", "")
    assert pol.approved("open_pr", FIXTURE, "p1") is None
    approvals.decide(db, first, "approve", "test", "diff reviewed")
    assert pol.approved("open_pr", FIXTURE, "p1") is not None
    assert pol.approved("open_pr", FIXTURE, "other-diff") is None  # pinned to what was seen
    assert pol.approved("merge", FIXTURE, "p1") is None
    with pytest.raises(ApprovalError, match="already approved"):
        approvals.decide(db, first, "reject", "test", "changed my mind")
    with pytest.raises(ApprovalError, match="atomically claimed"):
        approvals.mark_executed(db, first, {"ok": True})
    assert approvals.claim_atomic(
        db, first, kind="open_pr", repository=FIXTURE, pin="p1"
    ) is not None
    approvals.mark_executed(db, first, {"ok": True})
    assert pol.approved("open_pr", FIXTURE, "p1") is None  # used once only
    with pytest.raises(ApprovalError, match="does not exist"):
        approvals.decide(db, 999, "approve", "test", "whatever")


def test_rejection_is_remembered_and_expiry(tmp_path: Path, db: Database) -> None:
    rejected = _request(db, "p2", "fp2")
    approvals.decide(db, rejected, "reject", "test", "not this way")
    assert approvals.recently_rejected(db, "open_pr", FIXTURE, "fp2")
    assert not approvals.recently_rejected(db, "open_pr", FIXTURE, "fp3")
    stale = _request(db, "p3", "fp3")
    with db.session() as s:
        row = s.get(Approval, stale)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    assert approvals.expire_stale(db) == 1
    assert approvals.get(db, stale)["status"] == "expired"  # type: ignore[index]
    with pytest.raises(ApprovalError, match="expired"):
        approvals.decide(db, stale, "approve", "test", "too late")


@pytest.mark.anyio
async def test_writer_refuses_pr_without_matching_approval(tmp_path: Path,
                                                           db: Database) -> None:
    remote = FakeRemote()
    remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTONOMY_MODE="3", NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    async with writer_for(remote, settings, db) as w:
        base = remote.repos[FIXTURE].refs["main"]
        await w.create_branch(FIXTURE, "nexus/fix/a", base, "main")
        c = await w.commit_files(FIXTURE, "nexus/fix/a", "main", base, {"calc.py": FIXED}, "x")
        with pytest.raises(PolicyViolation, match="approval"):
            await w.open_pull_request(FIXTURE, "nexus/fix/a", "main", "t", "b", pin=c.sha)
        approval_id, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=FIXTURE, pin=c.sha, branch="nexus/fix/a",
            commit_sha=c.sha, title="t"), "test")
        approvals.decide(db, approval_id, "approve", "test", "reviewed it")
        with pytest.raises(PolicyViolation, match="approval"):
            await w.open_pull_request(FIXTURE, "nexus/fix/a", "main", "t", "b", pin="wrong-sha")
        # Merely 'approved' without an atomic claim & OperationIntent must still fail closed.
        with pytest.raises(PolicyViolation, match="approval"):
            await w.open_pull_request(FIXTURE, "nexus/fix/a", "main", "t", "b",
                                      pin=c.sha, head_sha=c.sha)
        claimed = approvals.claim_atomic(
            db, approval_id, kind="open_pr", repository=FIXTURE,
            pin=c.sha, branch="nexus/fix/a", commit_sha=c.sha,
            intent_operation_id="op-writer-pr-approval-test",
        )
        assert claimed is not None and claimed["id"] == approval_id
        with pytest.raises(PolicyViolation, match="approval"):
            await w.open_pull_request(FIXTURE, "nexus/fix/a", "main", "t", "b",
                                      pin="wrong-sha", claimed_approval_id=claimed["id"])
        await w.open_pull_request(FIXTURE, "nexus/fix/a", "main", "t", "b",
                                  pin=c.sha, head_sha=c.sha, claimed_approval_id=claimed["id"])
        with pytest.raises(PolicyViolation, match="approval"):
            await w.merge_pull_request(FIXTURE, 1, c.sha, "merge")


# ------------------------------------------------------------------ end-to-end repair flows
@pytest.mark.anyio
async def test_assist_mode_waits_for_approval_then_publishes(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    # Mode 3 on the repository itself: isolated branch is pushed, PR & merge wait for approvals.
    AutonomyPolicy(settings, db).set_repository(FIXTURE, "test", WHY, fields={"mode": 3})
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
        assert out.status == "awaiting_approval", out.reasons
        assert out.branch and out.head_sha
        assert remote.repos[FIXTURE].pulls == {}
        [pending] = approvals.list_approvals(db, "pending")
        assert pending["kind"] == "open_pr" and pending["subject_id"] == out.job_id
        assert pending["commit_sha"] == out.head_sha
        with db.session() as s:
            job = s.get(RepairJob, out.job_id)
            assert job is not None and job.patch == {"calc.py": FIXED}
            assert pending["pin"] == job.head_sha
            assert s.get(ScanFinding, finding_id).status == "fixing"  # type: ignore[union-attr]
        # a second repair of the same finding is refused while the first is pending
        assert next_fixable(db, FIXTURE) is None
        approvals.decide(db, pending["id"], "approve", "test", "diff looks right")
        published = await repair_service.open_approved_pr(
            settings, db, out.job_id, writer=w, reader=r, approval_id=pending["id"]
        )
        assert published.status == "pr_opened", published.reasons
        merge_out = await repair_service.merge_approved_pr(settings, db, out.job_id, writer=w,
                                                           reader=r)
        assert merge_out.status == "pr_opened"
        assert "waiting for merge approval" in merge_out.reasons[0]
        merge = next(a for a in approvals.list_approvals(db, "pending") if a["kind"] == "merge")
        approvals.decide(db, merge["id"], "approve", "test", "CI is green, merge it")
        merged = await repair_service.merge_approved_pr(settings, db, out.job_id, writer=w,
                                                        reader=r, approval_id=merge["id"])
    assert merged.status == "merged", merged.reasons
    assert remote.files_at(FIXTURE, "main")["calc.py"] == FIXED
    with db.session() as s:
        assert audit.verify(s).ok
        merged_entry = s.scalars(select(AuditLog).where(
            AuditLog.action == "repair.merged")).one()
        assert merged_entry.details["approved"] is True


@pytest.mark.anyio
async def test_rejected_proposal_reopens_finding_and_is_not_retried(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTONOMY_MODE="3", NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
        [pending] = approvals.list_approvals(db, "pending")
        approvals.decide(db, pending["id"], "reject", "test", "fix it differently")
        with db.session() as s:
            assert s.get(RepairJob, out.job_id).status == "branch_pushed"  # type: ignore[union-attr]
            assert s.get(ScanFinding, finding_id).status == "open"  # type: ignore[union-attr]
        assert next_fixable(db, FIXTURE) is None  # owner said no: do not ask again
        with pytest.raises(repair_service.RepairError, match="does not exist"):
            await repair_service.open_approved_pr(settings, db, 999, writer=w, reader=r)
        # opening a PR on the rejected proposal anyway is refused by the policy
        with pytest.raises(PolicyViolation, match="approval"):
            await repair_service.open_approved_pr(settings, db, out.job_id, writer=w, reader=r)
        with pytest.raises(PolicyViolation):
            await w.open_pull_request(FIXTURE, "nexus/fix/x", "main", "t", "b",
                                      pin=pending["pin"])
    assert remote.repos[FIXTURE].pulls == {}


@pytest.mark.anyio
async def test_controlled_mode_publishes_approved_category_only(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(tmp_path)
    pol = AutonomyPolicy(settings, db)
    pol.set_repository(FIXTURE, "test", WHY, fields={"mode": 4})
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
        assert out.status == "pr_opened" and out.pr_url, out.reasons  # opened on its own
        m = await repair_service.merge_approved_pr(settings, db, out.job_id, writer=w, reader=r)
    assert "waiting for merge approval" in m.reasons[0]  # mode 4 never merges alone
    assert remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY


@pytest.mark.anyio
async def test_keep_branch_rollback_policy(tmp_path: Path, db: Database,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(tmp_path)
    AutonomyPolicy(settings, db).set_repository(FIXTURE, "test", WHY,
                                                fields={"rollback": "keep_branch"})

    async def broken_pr(*_a: object, **_k: object) -> dict[str, object]:
        from nexus.github.client import GitHubError

        raise GitHubError(422, "validation failed", "pulls")

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        monkeypatch.setattr(w, "open_pull_request", broken_pr)
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
    assert out.status == "failed"
    assert any(b.startswith("nexus/fix/") for b in remote.repos[FIXTURE].refs)  # kept


# ------------------------------------------------------------------ kill switch and planner
def test_kill_switch(tmp_path: Path, db: Database) -> None:
    settings = settings_for(tmp_path)
    queue = JobQueue(db)
    queue.enqueue("scan", "a/b")
    running = queue.enqueue("scan", "a/c")
    assert running is not None
    with db.session() as s:
        job = s.get(Job, running)
        assert job is not None
        job.status = "running"
    result = kill_switch(settings, db, "test", "something looks wrong")
    assert settings.stop_file.exists()
    assert result["mode_before"] == 5 and result["cancelled"] == 1
    assert result["cancel_requested"] == [running] and queue.cancel_requested(running)
    g = AutonomyPolicy(settings, db).global_settings()
    assert g["mode"] == 1 and g["mode_before_kill"] == 5
    settings.stop_file.unlink()  # resume clears the stop only
    assert AutonomyPolicy(settings, db).effective(FIXTURE).mode == 1
    AutonomyPolicy(settings, db).set_global("test", "all clear again", mode=4)
    assert AutonomyPolicy(settings, db).global_settings()["mode_before_kill"] is None


def test_planner_follows_the_policy(tmp_path: Path, db: Database) -> None:
    settings = fixture_settings_for(tmp_path, NEXUS_AUTO_CREATE_PROJECTS="false")
    add_repo(db, FIXTURE, 1)
    add_repo(db, REAL, 2)
    add_repo(db, f"{OWNER}/assisted", 3)
    AutonomyPolicy(settings, db).set_repository(f"{OWNER}/assisted", "test", WHY,
                                                fields={"mode": 3})
    plan_daily_cycle(settings, db)
    with db.session() as s:  # repairs are agent goals
        repairs = sorted(t or "" for t in s.scalars(select(AgentGoal.target).where(
            AgentGoal.kind == "repair")))
    # fixture (mode 5) and the assisted repo (mode 3: local proposals only); never the default
    assert repairs == [f"{OWNER}/assisted", FIXTURE]
    WritePolicy(settings, db).autonomy.set_global("test", "observe only", mode=1)
    JobQueue(db).cancel_queued()
    with db.session() as s:
        s.query(AgentGoal).delete()
    plan_daily_cycle(settings, db)
    with db.session() as s:
        queued = list(s.scalars(select(Job.kind).where(Job.status == "queued")))
        goals = list(s.scalars(select(AgentGoal.id)))
    assert "agents" not in queued and goals == [] and "scan" in queued


# ------------------------------------------------------------------ API
def test_autonomy_api(tmp_path: Path, db: Database) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    settings = fixture_settings_for(tmp_path, NEXUS_API_TOKEN="tok-autonomy")
    launched: list[str] = []

    def fake_launch(_settings: object, _db: object) -> int:
        launched.append("worker")
        return 4242

    add_repo(db, FIXTURE, 1)
    add_repo(db, REAL, 2)
    tok = {"X-Nexus-Token": "tok-autonomy"}
    with TestClient(create_app(settings, db, health_interval_s=0,
                               worker_launcher=fake_launch)) as http:
        overview = http.get("/api/autonomy").json()
        assert overview["global"]["mode"] == 5 and len(overview["modes"]) == 5
        by_name = {r["full_name"]: r for r in overview["repositories"]}
        assert by_name[FIXTURE.lower()]["mode"] == 5
        assert by_name[REAL.lower()]["operations"]["open_pr"]["permission"] == "deny"
        assert http.get("/api/state").json()["autonomy"]["pending_approvals"] == 0
        # every change needs the token and a reason
        url = f"/api/autonomy/repositories/{REAL}"
        assert http.post(url, json={"mode": 3, "reason": WHY}).status_code == 401
        assert http.post(url, json={"mode": 3}, headers=tok).status_code == 400
        assert http.post(url, json={"mode": 9, "reason": WHY}, headers=tok).status_code == 400
        done = http.post(url, json={"mode": 3, "operations": {"merge": "deny"},
                                    "reason": WHY}, headers=tok).json()
        assert done["mode"] == 3 and done["operations"]["merge"]["permission"] == "deny"
        # a field left out is unchanged; an explicit null resets it
        kept = http.post(url, json={"max_files": 2, "reason": WHY}, headers=tok).json()
        assert kept["mode"] == 3 and kept["max_files"] == 2
        reset = http.post(url, json={"mode": None, "reason": WHY}, headers=tok).json()
        assert reset["mode"] == 2 and reset["source"] == "default"
        assert http.post("/api/autonomy/repositories/bad name/x",
                         json={"reason": WHY}, headers=tok).status_code in (400, 404)
        removed = http.post(f"{url}/reset", json={"reason": WHY}, headers=tok).json()
        assert removed["removed"] is True
        g = http.post("/api/autonomy/global", json={"mode": 4, "reason": WHY}, headers=tok)
        assert g.status_code == 200 and g.json()["mode"] == 4
        # approvals: decide needs a reason; approving queues the action and starts a worker
        approval_id, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=FIXTURE, pin="d1", title="t"), "test")
        pending = http.get("/api/approvals", params={"status": "pending"}).json()
        assert [a["id"] for a in pending] == [approval_id]
        decide = f"/api/approvals/{approval_id}/decide"
        assert http.post(decide, json={"decision": "approve", "reason": WHY}).status_code == 401
        assert http.post(decide, json={"decision": "approve"}, headers=tok).status_code == 400
        assert http.post(decide, json={"decision": "maybe", "reason": WHY},
                         headers=tok).status_code == 400
        ok = http.post(decide, json={"decision": "approve", "reason": WHY}, headers=tok).json()
        assert ok["approval"]["status"] == "approved" and ok["job_id"] and ok["worker_started"]
        assert launched == ["worker"]
        assert http.post(decide, json={"decision": "reject", "reason": WHY},
                         headers=tok).status_code == 409
        assert http.post("/api/approvals/999/decide", json={"decision": "approve",
                                                            "reason": WHY},
                         headers=tok).status_code == 404
        history = http.get("/api/autonomy/history").json()
        assert {"autonomy.global_changed", "approval.approved"} <= {h["action"] for h in history}
        # kill switch
        assert http.post("/api/autonomy/kill", json={"reason": "x"},
                         headers=tok).status_code == 400
        killed = http.post("/api/autonomy/kill", json={"reason": "stop everything now"},
                           headers=tok).json()
        assert killed["mode"] == 1 and killed["mode_before"] == 4
        assert http.get("/api/autonomy").json()["global"]["stop"] is True
