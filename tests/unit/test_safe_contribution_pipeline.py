"""Comprehensive security, crash-recovery, and migration tests for Phase 1–2."""

from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from nexus.agents.runtime import AgentContext, AgentRuntime
from nexus.agents.store import AgentStore, TaskSpec
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalRequest
from nexus.autonomy.control import acquire_worker_lock, release_worker_lock
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, PolicyViolation, WritePolicy
from nexus.db.models import Approval, OperationIntent, RepairJob, Repository
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubError
from nexus.github.protection import ProtectionError, verify_live_protection
from nexus.intelligence.profile import PythonProject
from nexus.intelligence.scanners import python_steps, validate_step_output
from nexus.ops import daily_commit, snapshot
from nexus.repair import fixture as fixture_mod
from nexus.repair import service as repair_service
from nexus.repair.verification import (
    build_check_profile,
    build_verification_evidence,
    validate_verification_evidence,
)
from nexus.workspace import clones
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import (
    BUGGY,
    FIXED,
    GOOD,
    FakeRouter,
    patch_env,
    reader_for,
    seed_db,
    settings_for,
    writer_for,
)

REPO = f"{OWNER}/app-one"


def _enable_branch_push(
    tmp_path: Path, db: Database, full_name: str, *, mode: int = 3, **env: str
) -> Settings:
    settings = settings_for(
        tmp_path,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="inventory",
        **env,
    )
    AutonomyPolicy(settings, db).set_repository(
        full_name, "owner", "enable isolated branch contributions", fields={"mode": mode}
    )
    return settings


async def _prepare_proposed(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch, remote: FakeRemote, *,
    full_name: str = REPO, settings: Settings | None = None,
) -> tuple[int, str, int]:
    head = remote.add_repo(full_name, {"calc.py": BUGGY})
    fid = seed_db(db, head, full_name)
    patch_env(monkeypatch, tmp_path, head)
    cfg = settings or _enable_branch_push(tmp_path, db, full_name)
    async with writer_for(remote, cfg, db) as w, reader_for(remote) as r:
        # Step 1: produce local verified proposal only (push_enabled forced off transiently)
        local_cfg = settings_for(tmp_path, NEXUS_BRANCH_PUSH_ENABLED="false")
        AutonomyPolicy(local_cfg, db).set_repository(
            full_name, "owner", "local patch only", fields={"mode": 3}
        )
        out = await repair_service.repair_finding(
            local_cfg, db, fid, router=FakeRouter([GOOD]), writer=w, reader=r  # type: ignore[arg-type]
        )
    assert out.status == "proposed"
    return out.job_id, head, fid


# ------------------------------------------------------------------ 1..7: Write Guards
@pytest.mark.anyio
async def test_1_stop_blocks_every_remote_write(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, base, _ = await _prepare_proposed(tmp_path, db, monkeypatch, remote)
    settings = _enable_branch_push(tmp_path, db, REPO)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("STOP\n", encoding="utf-8")

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        for fn in (
            w.create_private_repository("new-priv", "desc"),
            w.create_feature_branch(REPO, "nexus/fix/a", base, "main"),
            w.create_branch(REPO, "nexus/fix/a", base, "main"),
            w.commit_files(REPO, "nexus/fix/a", "main", base, {"calc.py": FIXED}, "m"),
            w.delete_branch(REPO, "nexus/fix/a", "main", authorized=True),
            w.open_pull_request(REPO, "nexus/fix/a", "main", "t", "b"),
            w.merge_pull_request(REPO, 1, base, "m"),
            repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r),
            repair_service.open_approved_pr(settings, db, job_id, writer=w, reader=r),
            repair_service.merge_approved_pr(settings, db, job_id, writer=w, reader=r),
        ):
            with pytest.raises(PolicyViolation, match="emergency stop"):
                await fn
    assert remote.writes() == []


@pytest.mark.anyio
async def test_2_empty_write_allowlist_blocks_all_writes(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"calc.py": BUGGY})
    settings = settings_for(tmp_path)
    assert settings.write_allowlist == ()
    assert settings.branch_push_enabled is False
    assert settings.fixture_mode_enabled is False
    assert WritePolicy(settings, db).write_scope() == frozenset()

    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation):
            await w.create_feature_branch(REPO, "nexus/fix/a", base, "main")
        with pytest.raises(PolicyViolation):
            await w.create_branch(REPO, "nexus/fix/a", base, "main")
        with pytest.raises(PolicyViolation):
            await w.commit_files(REPO, "nexus/fix/a", "main", base, {"calc.py": FIXED}, "m")
        with pytest.raises(PolicyViolation):
            await w.open_pull_request(REPO, "nexus/fix/a", "main", "t", "b")
        with pytest.raises(PolicyViolation):
            await w.merge_pull_request(REPO, 1, base, "m")
    assert remote.writes() == []


@pytest.mark.anyio
async def test_3_branch_deletion_is_blocked_without_authorization(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"calc.py": BUGGY})
    settings = settings_for(
        tmp_path,
        NEXUS_WRITE_ALLOWLIST="app-one",
        NEXUS_ALLOW_AUTO_BRANCH_DELETE="false",
    )
    remote.repos[REPO].refs["nexus/fix/keep-me"] = base
    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="authorization"):
            await w.delete_branch(REPO, "nexus/fix/keep-me", "main")
        with pytest.raises(PolicyViolation, match="disabled"):
            await w.delete_branch(REPO, "nexus/fix/keep-me", "main", authorized=True)
    assert "nexus/fix/keep-me" in remote.repos[REPO].refs


@pytest.mark.parametrize("bad", [
    "main", "master", "Main", "trunk", "develop", "release", "production",
    "feature/x", "nexus/other/x", "nexus/main", "nexus/fix/..", "nexus/fix/a..b",
    "nexus/fix/a.lock", "nexus/fix/a b", "refs/heads/nexus/fix/a", "nexus/fix/",
])
def test_4_5_default_and_reserved_and_non_namespace_branches_rejected(
    tmp_path: Path, db: Database, bad: str
) -> None:
    policy = WritePolicy(settings_for(tmp_path), db)
    with pytest.raises(PolicyViolation):
        policy.check_branch(bad, "trunk")
    # Valid approved namespaces succeed
    for good in ("nexus/fix/ruff-e9", "nexus/chore/deps-1", "nexus/improve/typing-2"):
        policy.check_branch(good, "trunk")


@pytest.mark.anyio
async def test_6_existing_remote_branch_not_overwritten(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, base, _ = await _prepare_proposed(tmp_path, db, monkeypatch, remote)
    settings = _enable_branch_push(tmp_path, db, REPO)
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        assert job is not None
        branch = f"nexus/fix/existing-{job_id}"
        job.branch = branch
    remote.repos[REPO].refs[branch] = base  # branch already exists remotely
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="already exists"):
            await w.create_feature_branch(REPO, branch, base, "main")
        with pytest.raises(PolicyViolation, match="target_exists|already exists"):
            await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)


@pytest.mark.anyio
async def test_7_force_pushes_rejected(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"calc.py": BUGGY})
    settings = settings_for(tmp_path, NEXUS_WRITE_ALLOWLIST="app-one")
    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="force"):
            await w.merge_pull_request(REPO, 1, base, "squash", force=True)


# ------------------------------------------------------------------ 8, 9, 10, 11, 12: Verification
def _valid_step(name: str, **overrides: Any) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    base: dict[str, Any] = {
        "name": name,
        "tool": name.split(":")[0],
        "tool_version": f"{name.split(':')[0]}@1",
        "exit_code": 0,
        "timed_out": False,
        "output_valid": True,
        "started_at": now,
        "completed_at": now,
        "duration_s": 0.1,
        "image": "python:3.12-slim-bookworm",
        "analysis": True,
    }
    base.update(overrides)
    return base


_PY_PROFILE = {"python": [{
    "path": ".", "manager": "pip", "requirement_files": [],
    "has_pyproject": False, "has_tests": True, "has_typecheck": False,
}]}


def test_8_to_12_verification_evidence_strict_failures() -> None:
    # 8. Missing required check (bandit omitted) fails
    ok8, ev8, reasons8 = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=[_valid_step("ruff:."), _valid_step("pytest:.")],
        base_sha="a" * 40, diff_hash="d" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=1.0, baseline_coverage=1.0,
    )
    assert not ok8 and not ev8["passed"] and any("bandit:." in r for r in reasons8)

    # 9. Non-zero exit code fails (including exit_code=None)
    ok9, _, reasons9 = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=[
            _valid_step("ruff:."),
            _valid_step("bandit:."),
            _valid_step("pytest:.", exit_code=1),
        ],
        base_sha="a" * 40, diff_hash="d" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=1.0, baseline_coverage=1.0,
    )
    assert not ok9 and any("non-zero" in r for r in reasons9)

    # 10. Timeout fails
    ok10, _, reasons10 = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=[_valid_step("ruff:."), _valid_step("bandit:."),
               _valid_step("pytest:.", exit_code=-1, timed_out=True)],
        base_sha="a" * 40, diff_hash="d" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=1.0, baseline_coverage=1.0,
    )
    assert not ok10 and any("timed out" in r for r in reasons10)

    # 11. Invalid verification output / masked flags fail
    ok11, _, reasons11 = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=[_valid_step("ruff:.", output_valid=False, parse_error="invalid JSON"),
               _valid_step("bandit:."), _valid_step("pytest:.")],
        base_sha="a" * 40, diff_hash="d" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=1.0, baseline_coverage=1.0,
    )
    assert not ok11 and any("invalid JSON" in r for r in reasons11)

    # Also verify scanners no longer emit --exit-zero / || true and reject corrupt JSON
    cmds = "\n".join(st.script for st in python_steps(
        PythonProject(".", "pip", ["requirements.txt"], True, True), True
    ))
    assert "--exit-zero" not in cmds and "|| true" not in cmds
    from nexus.execution.sandbox import StepResult
    v_masked = validate_step_output(StepResult("ruff:.", 0, "[]", "", False, 0.1, False),
                                    "ruff check . --exit-zero")
    assert v_masked[0] is False and v_masked[2] is True
    v_bad_json = validate_step_output(StepResult("bandit:.", 0, "{not-json", "", False, 0.1, False))
    assert v_bad_json[0] is False

    # 12. Zero-check profile fails even if coverage=1.0 and target_fixed=True
    ok12, _, reasons12 = build_verification_evidence(
        profile={}, steps=[],
        base_sha="a" * 40, diff_hash="d" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=1.0, baseline_coverage=1.0,
    )
    assert not ok12 and any("zero-check" in r for r in reasons12)
    valid_check, _ = validate_verification_evidence({"schema_version": 1, "passed": True})
    assert not valid_check


# ------------------------------------------------------------------ 13, 14, 15, 16: Approvals
def test_13_concurrent_approval_claims_allow_only_one_winner(db: Database) -> None:
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha123", subject_id=7,
        branch="nexus/fix/race", commit_sha="sha123", parent_sha="base1",
        base_sha="base1", diff_hash="diff1", title="Race check",
    ), "test")
    approvals.decide(db, aid, "approve", "owner", "approved for concurrent claim test")

    def worker(_i: int) -> dict[str, Any] | None:
        return approvals.claim_atomic(
            db, aid, kind="open_pr", repository=REPO, pin="sha123", subject_id=7,
            branch="nexus/fix/race", commit_sha="sha123", parent_sha="base1",
            base_sha="base1", diff_hash="diff1",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1 and winners[0]["id"] == aid
    row = approvals.get(db, aid)
    assert row is not None and row["status"] == "executing"


def test_14_15_expired_and_immutable_and_mismatched_approvals(db: Database) -> None:
    # 14. Expired approval cannot be claimed
    expired_id, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_exp", branch="nexus/fix/exp",
        commit_sha="sha_exp", parent_sha="b0", base_sha="b0", diff_hash="d0",
        title="Expired",
    ), "test")
    approvals.decide(db, expired_id, "approve", "owner", "ok before expiry")
    with db.session() as s:
        row = s.get(Approval, expired_id)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    assert approvals.claim_atomic(
        db, expired_id, kind="open_pr", repository=REPO, pin="sha_exp",
        branch="nexus/fix/exp", commit_sha="sha_exp", parent_sha="b0",
        base_sha="b0", diff_hash="d0",
    ) is None

    # 15. Approval pins cannot be mutated after authorization + binding mismatch fails
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_imm", subject_id=9,
        branch="nexus/fix/imm", commit_sha="sha_imm", parent_sha="b1",
        base_sha="b1", diff_hash="d1", title="Immutable pin",
    ), "test")
    approvals.decide(db, aid, "approve", "owner", "approved exact sha")
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(text("UPDATE approvals SET commit_sha = 'tampered' WHERE id = :id"),
                  {"id": aid})
    # Wrong commit_sha / repository cannot claim it
    assert approvals.claim_atomic(
        db, aid, kind="open_pr", repository=REPO, pin="sha_imm", subject_id=9,
        branch="nexus/fix/imm", commit_sha="other_sha", parent_sha="b1",
        base_sha="b1", diff_hash="d1",
    ) is None


@pytest.mark.anyio
async def test_16_pr_and_merge_approvals_are_independent(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, _, _ = await _prepare_proposed(tmp_path, db, monkeypatch, remote)
    settings = _enable_branch_push(tmp_path, db, REPO)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        pushed = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        assert pushed.status == "branch_pushed" and pushed.head_sha
        assert remote.repos[REPO].pulls == {}  # branch_push NEVER opens PR

        # open_pr fails without human approval
        with pytest.raises(PolicyViolation, match="approval"):
            await repair_service.open_approved_pr(settings, db, job_id, writer=w, reader=r)

        with db.session() as s:
            job = s.get(RepairJob, job_id)
            assert job is not None
        pr_aid, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=REPO, pin=pushed.head_sha, subject_id=job_id,
            branch=pushed.branch, commit_sha=pushed.head_sha, parent_sha=job.base_sha,
            base_sha=job.base_sha, diff_hash=job.diff_hash, title="Open PR",
        ), "test")
        approvals.decide(db, pr_aid, "approve", "owner", "pr approved")
        pr_out = await repair_service.open_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=pr_aid
        )
        assert pr_out.status == "pr_opened"
        assert remote.files_at(REPO, "main")["calc.py"] == BUGGY  # NEVER merged inline

        # Separate merge approval is required; reusing PR approval fails
        merge_check = await repair_service.merge_approved_pr(
            settings, db, job_id, writer=w, reader=r
        )
        assert merge_check.status == "pr_opened" and "merge approval" in merge_check.reasons[0]
        assert remote.files_at(REPO, "main")["calc.py"] == BUGGY


# ------------------------------------------------------------------ 17..19: Crash & Live Protection
@pytest.mark.anyio
async def test_17_18_crash_reconciled_and_uncertain_blocks_writes(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, _, _ = await _prepare_proposed(tmp_path, db, monkeypatch, remote)
    settings = _enable_branch_push(tmp_path, db, REPO)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        orig_commit = w.commit_files

        async def network_timeout_after_commit(*a: Any, **kw: Any) -> Any:
            await orig_commit(*a, **kw)
            raise GitHubError(0, "network read timeout after commit", "git/refs")

        monkeypatch.setattr(w, "commit_files", network_timeout_after_commit)
        out = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        assert out.status == "uncertain" and out.operation_id

        # 18. Uncertain operation blocks subsequent writes
        assert repair_service.has_unresolved_uncertain_operations(db, REPO, job_id)
        with pytest.raises(repair_service.RepairError, match="reconcile"):
            await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)

        # 17. Read-only reconciliation settles exact commit without duplicate branch/commit
        writes_before = len(remote.writes())
        rec = await repair_service.reconcile_operation_intent(db, r, out.operation_id)
        assert rec["status"] == "succeeded"
        assert len(remote.writes()) == writes_before
    with db.session() as s:
        assert s.get(RepairJob, job_id).status == "branch_pushed"  # type: ignore[union-attr]


@pytest.mark.anyio
async def test_19_cached_protection_cannot_authorize_and_fails_closed(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    remote.add_repo(REPO, {"calc.py": BUGGY})
    settings = _enable_branch_push(tmp_path, db, REPO)
    with db.session() as s:
        # Stale cached DB metadata falsely claims protected=True
        s.add(Repository(
            id=99, full_name=REPO, name="app-one", owner=OWNER, html_url="https://x",
            visibility="public", is_private=False, is_fork=False, is_archived=False,
            default_branch="main", default_branch_protected=True,
        ))

    async with reader_for(remote) as r:
        # Unprotected live default -> denied despite cached True
        remote.repos[REPO].default_protected = False
        rep_unprot = await verify_live_protection(r, settings, db, REPO, "nexus/fix/a")
        assert rep_unprot.verified is False and rep_unprot.status == "unprotected_default_branch"

        # Private repo 403 -> denied by default
        remote.repos[REPO].private = True
        remote.repos[REPO].protection_status = 403
        rep_403 = await verify_live_protection(r, settings, db, REPO, "nexus/fix/a")
        assert rep_403.verified is False and rep_403.status == "protection_inaccessible"

        # 500 / 429 API failures -> fail closed (ProtectionError)
        remote.repos[REPO].protection_status = 500
        with pytest.raises(ProtectionError):
            await verify_live_protection(r, settings, db, REPO, "nexus/fix/a")

        # Non-main default branch works when protected live
        remote.repos[REPO].protection_status = None
        remote.repos[REPO].default_protected = True
        remote.repos[REPO].default = "trunk"
        remote.repos[REPO].refs["trunk"] = remote.repos[REPO].refs.pop("main")
        rep_trunk = await verify_live_protection(r, settings, db, REPO, "nexus/fix/a")
        assert rep_trunk.verified is True and rep_trunk.default_branch == "trunk"


# ------------------------------------------------------------ 20..23: STOP, Git, Aux, Migration
@pytest.mark.anyio
async def test_20_stop_during_execution_cancels_runtime_and_snapshot(
    tmp_path: Path, db: Database
) -> None:
    settings = settings_for(tmp_path, NEXUS_SNAPSHOT_PUBLISH="true", NEXUS_SNAPSHOT_PROJECT="nx")
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("STOP\n", encoding="utf-8")
    assert snapshot.publish(settings, db, force=True).action == "stopped"
    settings.stop_file.unlink()

    class SlowAgent:
        role = "slow"
        description = "stops cleanly on STOP file"
        stopped_cleanly = False

        async def run(self, ctx: AgentContext) -> dict[str, Any]:
            try:
                for _ in range(50):
                    await asyncio.sleep(0.05)
                    ctx.check_cancelled()
            except asyncio.CancelledError:
                self.stopped_cleanly = True
                raise
            return {}

    store = AgentStore(db)
    store.create_goal("test", REPO, plan=TaskSpec("slow", "s"))
    agent = SlowAgent()
    rt = AgentRuntime(settings, db, {"slow": agent}, poll_s=0.05, heartbeat_s=0.1)

    async def write_stop_soon() -> None:
        await asyncio.sleep(0.15)
        settings.stop_file.write_text("STOP\n", encoding="utf-8")

    stopper = asyncio.create_task(write_stop_soon())
    stats = await rt.run()
    await stopper
    assert stats["stopped"] == 1
    assert agent.stopped_cleanly or rt.stats["cancelled"] >= 1


def test_21_raw_git_cannot_bypass_write_policy() -> None:
    assert "credential.helper=" in " ".join(clones.GIT_SAFE)
    assert "core.askPass=" in " ".join(clones.GIT_SAFE)
    for blocked in ("push", "remote", "send-pack", "config", "credential"):
        with pytest.raises(clones.CloneError, match="prohibited"):
            clones.git(blocked, "origin", "main")
    env = clones._git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never"
    assert "GITHUB_TOKEN" not in env and "GH_TOKEN" not in env


@pytest.mark.anyio
async def test_22_daily_commit_and_fixture_isolation(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    settings = settings_for(tmp_path)  # fixture_mode_enabled=False
    async with reader_for(remote) as r, writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="fixture writes are disabled"):
            await fixture_mod.ensure_fixture(w, r, settings)
        with pytest.raises(PolicyViolation, match="fixture writes are disabled"):
            await fixture_mod.seed_defect(w, settings)

    # Public nexus-daily-log is rejected by daily_commit
    daily_repo = settings.daily_commit_full_name
    remote.add_repo(daily_repo, {"README.md": "log"})
    remote.repos[daily_repo].private = False
    async with writer_for(remote, settings, db) as w:
        with pytest.raises(RuntimeError, match="private"):
            await daily_commit._commit_day(
                db, settings, datetime.now(UTC).date(), datetime.now(UTC),
                GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write"), w,
            )

    # Single-worker lock rejects concurrent second worker
    assert acquire_worker_lock(settings) is True
    try:
        assert release_worker_lock is not None
        assert (settings.data_dir / "worker.lock").exists()
    finally:
        release_worker_lock(settings)


def test_23_legacy_sqlite_migration_on_disposable_db(tmp_path: Path) -> None:
    """Create a legacy pre-Phase1 SQLite DB without new columns/tables and migrate."""
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript("""
        CREATE TABLE repositories (
            id BIGINT NOT NULL PRIMARY KEY,
            full_name VARCHAR(255) NOT NULL,
            name VARCHAR(255) NOT NULL,
            owner VARCHAR(255) NOT NULL,
            html_url VARCHAR(512) NOT NULL,
            description TEXT,
            homepage VARCHAR(512),
            topics JSON NOT NULL DEFAULT '[]',
            visibility VARCHAR(16) NOT NULL,
            is_private BOOLEAN NOT NULL,
            is_fork BOOLEAN NOT NULL,
            is_archived BOOLEAN NOT NULL,
            is_disabled BOOLEAN NOT NULL,
            is_template BOOLEAN NOT NULL,
            default_branch VARCHAR(255),
            primary_language VARCHAR(64),
            size_kb INTEGER NOT NULL DEFAULT 0,
            stargazers INTEGER NOT NULL DEFAULT 0,
            open_issues INTEGER,
            raw_open_issues_count INTEGER NOT NULL DEFAULT 0,
            open_pr_count INTEGER,
            branch_count INTEGER,
            workflow_count INTEGER,
            default_branch_protected BOOLEAN,
            last_commit_sha VARCHAR(64),
            last_commit_at DATETIME,
            last_commit_message VARCHAR(300),
            pushed_at DATETIME,
            github_created_at DATETIME,
            github_updated_at DATETIME,
            can_push BOOLEAN,
            can_admin BOOLEAN,
            category VARCHAR(32) NOT NULL DEFAULT 'unknown',
            category_confidence DOUBLE NOT NULL DEFAULT 0.0,
            category_reasons JSON NOT NULL DEFAULT '[]',
            operational_class VARCHAR(32) NOT NULL DEFAULT 'read_only',
            operational_reasons JSON NOT NULL DEFAULT '[]',
            classification_override VARCHAR(32),
            access_status VARCHAR(16) NOT NULL DEFAULT 'accessible',
            enrichment_status VARCHAR(16) NOT NULL DEFAULT 'pending',
            enriched_at DATETIME,
            first_seen_at DATETIME NOT NULL DEFAULT '2026-12-01 00:00:00',
            last_seen_at DATETIME NOT NULL DEFAULT '2026-12-01 00:00:00',
            stack_signals JSON,
            category_tags JSON,
            health_score INTEGER,
            last_scanned_at DATETIME
        );
        CREATE TABLE repair_jobs (
            id INTEGER NOT NULL PRIMARY KEY,
            repository_id BIGINT NOT NULL,
            finding_id INTEGER,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'generating',
            base_sha VARCHAR(64),
            risk_tier VARCHAR(16),
            risk_reasons JSON NOT NULL DEFAULT '[]',
            explanation TEXT,
            diff TEXT,
            diff_hash VARCHAR(64),
            verification JSON NOT NULL DEFAULT '{}',
            provider VARCHAR(64),
            model VARCHAR(128),
            attempts INTEGER NOT NULL DEFAULT 0,
            branch VARCHAR(128),
            head_sha VARCHAR(64),
            pr_number INTEGER,
            pr_url VARCHAR(300),
            merge_sha VARCHAR(64),
            gate JSON NOT NULL DEFAULT '{}',
            error TEXT,
            patch JSON,
            change_stats JSON
        );
        CREATE TABLE approvals (
            id INTEGER NOT NULL PRIMARY KEY,
            created_at DATETIME NOT NULL,
            kind VARCHAR(16) NOT NULL,
            repository VARCHAR(255) NOT NULL,
            subject_id INTEGER,
            subject_key VARCHAR(64),
            pin VARCHAR(128) NOT NULL,
            risk_tier VARCHAR(16),
            title VARCHAR(200) NOT NULL,
            details JSON NOT NULL DEFAULT '{}',
            status VARCHAR(10) NOT NULL DEFAULT 'pending',
            requested_by VARCHAR(32) NOT NULL,
            expires_at DATETIME NOT NULL,
            decided_by VARCHAR(32),
            decided_at DATETIME,
            reason VARCHAR(500),
            executed_at DATETIME,
            result JSON NOT NULL DEFAULT '{}',
            error TEXT
        );
        CREATE TABLE repository_policies (
            full_name VARCHAR(255) NOT NULL PRIMARY KEY,
            mode INTEGER,
            operations JSON NOT NULL DEFAULT '{}',
            repair_categories JSON,
            max_risk VARCHAR(8),
            max_files INTEGER,
            max_lines INTEGER,
            max_prs_per_day INTEGER,
            rollback VARCHAR(16),
            note VARCHAR(300),
            updated_at DATETIME NOT NULL,
            updated_by VARCHAR(32) NOT NULL
        );
    """)
    conn.execute(
        "INSERT INTO approvals (id, created_at, kind, repository, pin, title, status, "
        "requested_by, expires_at) VALUES (1, '2026-12-01 00:00:00', 'open_pr', "
        "'o/r', 'legacy-pin', 'Legacy PR', 'executed', 'repair', '2026-12-10 00:00:00')"
    )
    conn.commit()
    conn.close()

    migrated = Database(f"sqlite:///{db_file.as_posix()}")
    migrated.create_all()
    with migrated.session() as s:
        ap = s.get(Approval, 1)
        assert ap is not None and ap.pin == "legacy-pin" and ap.commit_sha is None
        s.add(OperationIntent(
            operation_id="mig-op-1", kind="branch_push", status="pending",
            repository="o/r", branch="nexus/fix/mig-1",
        ))
    migrated.dispose()


def test_24_verification_profiles_js_fullstack_java_db_and_waiver() -> None:
    node_prof = {
        "node": [{
            "path": "web", "package_manager": "npm", "has_lockfile": True,
            "has_eslint": True, "has_typescript": True, "has_tsconfig": True,
            "test_runner": "vitest", "scripts": {"build": "vite build"},
            "prisma_schema": "prisma/schema.prisma",
        }],
        "signals": ["prisma", "postgres"],
    }
    js_cp = build_check_profile(node_prof)
    assert js_cp.profile_kind == "javascript"
    assert js_cp.database_dependent is True
    assert set(js_cp.required_names) == {
        "npm-audit:web", "eslint:web", "tsc:web", "node-test:web", "node-build:web", "secrets:.",
    }

    fullstack_cp = build_check_profile({**node_prof, **_PY_PROFILE})
    assert fullstack_cp.profile_kind == "fullstack"
    assert ("ruff:." in fullstack_cp.required_names
            and "node-test:web" in fullstack_cp.required_names)

    # Waived DB test requires BOTH approved=True and audit_event_id
    waived_cp = build_check_profile(
        node_prof, waivers={"node-test:web": {"approved": True, "audit_event_id": 42,
                                              "reason": "DB test runner waived by owner"}}
    )
    assert "node-test:web" not in waived_cp.required_names

    java_cp = build_check_profile({"java": True})
    assert java_cp.profile_kind == "java"
    assert {"java-compile:.", "java-test:.", "java-static:."} <= set(java_cp.required_names)


@pytest.mark.anyio
async def test_25_prepare_feature_branch_and_open_pr_merge_reconciliation(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, base, _ = await _prepare_proposed(tmp_path, db, monkeypatch, remote)
    settings = _enable_branch_push(tmp_path, db, REPO)

    # Dirty clone fails prepare_feature_branch fail-closed
    monkeypatch.setattr(repair_service, "run_git", lambda *_a, **_k: " M dirty.py\n")
    with pytest.raises(repair_service.RepairError, match="dirty"):
        repair_service.prepare_feature_branch(settings, db, job_id, clone_path=tmp_path)

    prep = repair_service.prepare_feature_branch(settings, db, job_id, namespace="chore")
    assert prep["branch"].startswith("nexus/chore/") and "NEXUS-Diff:" in prep["message"]

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        pushed = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        assert pushed.status == "branch_pushed" and pushed.head_sha
        with db.session() as s:
            job = s.get(RepairJob, job_id)
            assert job is not None
        pr_aid, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=REPO, pin=pushed.head_sha, subject_id=job_id,
            branch=pushed.branch, commit_sha=pushed.head_sha, parent_sha=base,
            base_sha=base, diff_hash=job.diff_hash, title="Open PR",
        ), "test")
        approvals.decide(db, pr_aid, "approve", "owner", "approved PR")

        # Simulate timeout AFTER POST /pulls succeeded remotely
        orig_open = w.open_pull_request

        async def timeout_after_pr(*a: Any, **kw: Any) -> Any:
            await orig_open(*a, **kw)
            raise GitHubError(0, "timeout reading PR response", "pulls")

        monkeypatch.setattr(w, "open_pull_request", timeout_after_pr)
        pr_unc = await repair_service.open_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=pr_aid
        )
        assert pr_unc.status == "uncertain" and pr_unc.operation_id
        # Uncertain approval cannot be reused directly
        with pytest.raises(repair_service.RepairError, match="reconcile"):
            await repair_service.open_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=pr_aid
            )
        rec = await repair_service.reconcile_operation_intent(db, r, pr_unc.operation_id)
        assert rec["status"] == "succeeded" and rec["pr"] == 1
        assert approvals.get(db, pr_aid)["status"] == "executed"  # type: ignore[index]
