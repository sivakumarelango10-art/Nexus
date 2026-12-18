"""Regression and reproduction tests for Phase 1-2 security audit findings F-01..F-09."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from nexus import audit
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalRequest
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, PolicyViolation, WritePolicy
from nexus.db.models import (
    Approval,
    OperationIntent,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.execution.sandbox import StepResult
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient, GitHubError
from nexus.github.protection import ProtectionError, verify_live_protection
from nexus.intelligence.profile import NodeProject
from nexus.intelligence.scanners import node_steps, validate_step_output
from nexus.repair import service as repair_service
from nexus.repair.edits import digest, render_diff
from nexus.repair.verification import build_verification_evidence
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import (
    BUGGY,
    FIXED,
    fixture_settings_for,
    reader_for,
    settings_for,
    writer_for,
)

REPO = f"{OWNER}/app-one"
REPO_TWO = f"{OWNER}/app-two"
_PY_PROFILE = {"python": [{
    "path": ".", "manager": "pip", "requirement_files": [],
    "has_pyproject": False, "has_tests": True, "has_typecheck": False,
}]}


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


def _seed_proposed_job(
    db: Database,
    remote: FakeRemote,
    full_name: str,
    suffix: str,
    *,
    repo_id: int = 10,
) -> tuple[int, str]:
    base_sha = remote.add_repo(full_name, {"calc.py": BUGGY})
    remote.repos[full_name].default_protected = True
    remote.repos[full_name].private = False
    diff_text = render_diff({"calc.py": BUGGY}, {"calc.py": FIXED})
    diff_hash = digest(diff_text)
    now = datetime.now(UTC).isoformat()
    sec_meta = {
        "tool": "nexus-secrets",
        "tool_version": "builtin",
        "exit_code": 0,
        "timed_out": False,
        "output_valid": True,
        "started_at": now,
        "completed_at": now,
        "image": "host-read-only",
    }
    ok, ev, probs = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=[_valid_step("ruff:."), _valid_step("bandit:."), _valid_step("pytest:.")],
        base_sha=base_sha,
        diff_hash=diff_hash,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta=sec_meta,
    )
    assert ok, probs
    with db.session() as s:
        repo = s.get(Repository, repo_id)
        if repo is None:
            repo = Repository(
                id=repo_id,
                full_name=full_name,
                name=full_name.split("/")[1],
                owner=OWNER,
                html_url=f"https://github.com/{full_name}",
                visibility="public",
                is_private=False,
                is_fork=False,
                is_archived=False,
                default_branch="main",
                can_push=True,
            )
            s.add(repo)
            s.flush()
        scan = RepositoryScan(repository_id=repo.id, status="succeeded", head_sha=base_sha)
        s.add(scan)
        s.flush()
        finding = ScanFinding(
            scan_id=scan.id,
            repository_id=repo.id,
            tool="pytest",
            rule=f"fail-{suffix}",
            severity="high",
            confidence="confirmed",
            category="test",
            message="test failure",
            path="calc.py",
            line=2,
            fingerprint=hashlib.sha256(f"{full_name}:{suffix}".encode()).hexdigest(),
        )
        s.add(finding)
        s.flush()
        job = RepairJob(
            repository_id=repo.id,
            finding_id=finding.id,
            status="proposed",
            base_sha=base_sha,
            risk_tier="low",
            risk_reasons=["small bugfix"],
            explanation="fix calculation",
            diff=diff_text,
            diff_hash=diff_hash,
            patch={"calc.py": FIXED},
            verification=ev,
            change_stats={"files": 1, "lines": 2},
        )
        s.add(job)
        s.flush()
        audit.append(s, "repair", "contribution.verified", full_name, {
            "job_id": job.id,
            "base_sha": base_sha,
            "diff_hash": diff_hash,
            "required_checks": ev["required_checks"],
            "profile_kind": ev["profile_kind"],
        })
        return job.id, base_sha


def _enable_branch_push_settings(
    tmp_path: Path, db: Database, *repos: str, mode: int = 3
) -> Settings:
    settings = settings_for(
        tmp_path,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="inventory",
    )
    for full_name in repos:
        AutonomyPolicy(settings, db).set_repository(
            full_name, "owner", "enable isolated branch push", fields={"mode": mode}
        )
    return settings


# ------------------------------------------------------------------ F-01: PR/Merge Crash Recovery
@pytest.mark.anyio
async def test_f01_crash_before_pr_absent_does_not_deadlock_approval(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, base = _seed_proposed_job(db, remote, REPO, "f01a")
    settings = _enable_branch_push_settings(tmp_path, db, REPO)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        pushed = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        assert pushed.status == "branch_pushed" and pushed.head_sha and pushed.branch
        with db.session() as s:
            job = s.get(RepairJob, job_id)
            assert job is not None and job.diff_hash
            d_hash = job.diff_hash

        ap_id, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr",
            repository=REPO,
            pin=pushed.head_sha,
            subject_id=job_id,
            branch=pushed.branch,
            commit_sha=pushed.head_sha,
            parent_sha=base,
            base_sha=base,
            diff_hash=d_hash,
            title="Open PR",
        ), "agent")
        approvals.decide(db, ap_id, "approve", "owner", "approved for PR")

        async def cancel_before_post(*_a: Any, **_k: Any) -> dict[str, Any]:
            raise asyncio.CancelledError("simulated worker SIGINT before POST /pulls")

        monkeypatch.setattr(w, "open_pull_request", cancel_before_post)
        with pytest.raises(asyncio.CancelledError):
            await repair_service.open_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=ap_id
            )

        with db.session() as s:
            intent = s.query(OperationIntent).filter_by(job_id=job_id, kind="open_pr").one()
            op_id = intent.operation_id
            assert intent.status == "uncertain"
        assert approvals.get(db, ap_id)["status"] == "uncertain"  # type: ignore[index]

        rec = await repair_service.reconcile_operation_intent(db, r, op_id)
        assert rec["status"] == "failed" and rec["outcome"] == "pr_absent"
        # Approval must NOT remain stuck in 'executing' or 'uncertain'
        ap_after = approvals.get(db, ap_id)
        assert ap_after is not None and ap_after["status"] == "failed"
        with db.session() as s:
            job_after = s.get(RepairJob, job_id)
            assert job_after is not None and job_after.status == "branch_pushed"


@pytest.mark.anyio
async def test_f01_http_502_504_and_merge_reconciliation(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    job_id, base = _seed_proposed_job(db, remote, REPO, "f01b")
    settings = _enable_branch_push_settings(tmp_path, db, REPO)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        pushed = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        assert pushed.branch and pushed.head_sha
        with db.session() as s:
            job = s.get(RepairJob, job_id)
            assert job is not None and job.diff_hash
            d_hash = job.diff_hash

        ap_pr, _ = approvals.request(db, ApprovalRequest(
            kind="open_pr", repository=REPO, pin=pushed.head_sha, subject_id=job_id,
            branch=pushed.branch, commit_sha=pushed.head_sha, parent_sha=base,
            base_sha=base, diff_hash=d_hash, title="Open PR",
        ), "agent")
        approvals.decide(db, ap_pr, "approve", "owner", "approved")

        # Simulate upstream created PR then proxy returned HTTP 502 Bad Gateway
        orig_open = w.open_pull_request

        async def bad_gateway_after_pr(*a: Any, **kw: Any) -> dict[str, Any]:
            await orig_open(*a, **kw)
            raise GitHubError(502, "Bad Gateway", "pulls")

        monkeypatch.setattr(w, "open_pull_request", bad_gateway_after_pr)
        out_pr = await repair_service.open_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=ap_pr
        )
        assert out_pr.status == "uncertain" and out_pr.operation_id
        # Close PR remotely before reconciling to also verify state="all" PR lookup
        remote.repos[REPO].pulls[1]["state"] = "closed"
        rec_pr = await repair_service.reconcile_operation_intent(db, r, out_pr.operation_id)
        assert rec_pr["status"] == "succeeded" and rec_pr["pr"] == 1
        assert approvals.get(db, ap_pr)["status"] == "executed"  # type: ignore[index]

        # Reopen PR for merge crash recovery test (HTTP 504 before merge + CancelledError after)
        remote.repos[REPO].pulls[1]["state"] = "open"
        ap_m, _ = approvals.request(db, ApprovalRequest(
            kind="merge", repository=REPO, pin=pushed.head_sha, subject_id=job_id,
            branch=pushed.branch, commit_sha=pushed.head_sha, parent_sha=base,
            base_sha=base, diff_hash=d_hash, title="Merge PR #1",
        ), "agent")
        approvals.decide(db, ap_m, "approve", "owner", "merge approved")

        async def gateway_timeout_before_merge(*_a: Any, **_k: Any) -> str:
            raise GitHubError(504, "Gateway Timeout", "merge")

        monkeypatch.setattr(w, "merge_pull_request", gateway_timeout_before_merge)
        out_m = await repair_service.merge_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=ap_m
        )
        assert out_m.status == "uncertain" and out_m.operation_id
        rec_m = await repair_service.reconcile_operation_intent(db, r, out_m.operation_id)
        assert rec_m["status"] == "failed" and rec_m["outcome"] == "not_merged"
        assert approvals.get(db, ap_m)["status"] == "failed"  # type: ignore[index]
        with db.session() as s:
            assert s.get(RepairJob, job_id).status == "pr_opened"  # type: ignore[union-attr]

        # Fresh merge approval -> CancelledError AFTER remote merge landed -> reconciles merged
        ap_m2, _ = approvals.request(db, ApprovalRequest(
            kind="merge", repository=REPO, pin=pushed.head_sha, subject_id=job_id,
            branch=pushed.branch, commit_sha=pushed.head_sha, parent_sha=base,
            base_sha=base, diff_hash=d_hash, title="Merge PR #1 retry",
        ), "agent")
        approvals.decide(db, ap_m2, "approve", "owner", "merge retry approved")
        monkeypatch.undo()
        orig_merge = w.merge_pull_request

        async def cancel_after_merge(*a: Any, **kw: Any) -> str:
            sha = await orig_merge(*a, **kw)
            raise asyncio.CancelledError(f"worker interrupted after merge {sha}")

        monkeypatch.setattr(w, "merge_pull_request", cancel_after_merge)
        with pytest.raises(asyncio.CancelledError):
            await repair_service.merge_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=ap_m2
            )
        with db.session() as s:
            m2_op = s.query(OperationIntent).filter_by(approval_id=ap_m2).one().operation_id
        rec_m2 = await repair_service.reconcile_operation_intent(db, r, m2_op)
        assert rec_m2["status"] == "succeeded" and rec_m2.get("merge_sha")
        assert approvals.get(db, ap_m2)["status"] == "executed"  # type: ignore[index]


@pytest.mark.anyio
async def test_f01_concurrent_claim_with_atomic_intent(db: Database) -> None:
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_conc", subject_id=42,
        branch="nexus/fix/c", commit_sha="sha_conc", parent_sha="p1",
        base_sha="b1", diff_hash="d1", title="Concurrent",
    ), "agent")
    approvals.decide(db, aid, "approve", "owner", "looks safe")

    def claimer(i: int) -> dict[str, Any] | None:
        return approvals.claim_atomic(
            db, aid,
            kind="open_pr", repository=REPO, pin="sha_conc", subject_id=42,
            branch="nexus/fix/c", commit_sha="sha_conc", parent_sha="p1",
            base_sha="b1", diff_hash="d1",
            intent_operation_id=f"op_{i}",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        claims = list(pool.map(claimer, range(10)))
    winners = [c for c in claims if c is not None]
    assert len(winners) == 1
    with db.session() as s:
        intents = s.query(OperationIntent).filter_by(approval_id=aid).all()
        assert len(intents) == 1 and intents[0].status == "executing"


# ------------------------------------------------------------------ F-02 & F-07: Approvals
def test_f02_sql_triggers_block_status_rollback_pending_mutation_and_expiry_extend(
    db: Database,
) -> None:
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_trig", subject_id=5,
        branch="nexus/fix/t", commit_sha="sha_trig", parent_sha="p1",
        base_sha="b1", diff_hash="d1", title="Trigger guard",
    ), "agent")
    # Pending pin mutation via raw SQL must fail
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(text("UPDATE approvals SET commit_sha = 'tampered' WHERE id = :id"), {"id": aid})

    approvals.decide(db, aid, "approve", "owner", "approved")
    # Extending expires_at on approved row via raw SQL must fail
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET expires_at = '2099-01-01 00:00:00' WHERE id = :id"),
            {"id": aid},
        )

    claimed = approvals.claim_atomic(
        db, aid, kind="open_pr", repository=REPO, pin="sha_trig", subject_id=5,
        branch="nexus/fix/t", commit_sha="sha_trig", parent_sha="p1",
        base_sha="b1", diff_hash="d1",
    )
    assert claimed is not None
    approvals.mark_executed(db, aid, {"pr": 1})

    # Rolling back executed -> approved / pending / executing must fail at SQL layer
    for target_status in ("approved", "pending", "executing"):
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text("UPDATE approvals SET status = :st WHERE id = :id"),
                {"st": target_status, "id": aid},
            )


def test_f02_replay_request_blocked_for_executed_and_uncertain(db: Database) -> None:
    req_exec = ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_exec_1", subject_id=10,
        branch="nexus/fix/10", commit_sha="sha_exec_1", parent_sha="p1",
        base_sha="b1", diff_hash="d1", title="Executed",
    )
    aid1, _ = approvals.request(db, req_exec, "agent")
    approvals.decide(db, aid1, "approve", "owner", "approved for PR")
    approvals.claim_atomic(
        db, aid1, kind="open_pr", repository=REPO, pin="sha_exec_1", subject_id=10,
        branch="nexus/fix/10", commit_sha="sha_exec_1", parent_sha="p1",
        base_sha="b1", diff_hash="d1",
    )
    approvals.mark_executed(db, aid1, {"pr": 1})
    with pytest.raises(approvals.ApprovalError, match="executed"):
        approvals.request(db, req_exec, "agent")

    req_unc = ApprovalRequest(
        kind="merge", repository=REPO, pin="sha_unc_1", subject_id=11,
        branch="nexus/fix/11", commit_sha="sha_unc_1", parent_sha="p1",
        base_sha="b1", diff_hash="d1", title="Uncertain",
    )
    aid2, _ = approvals.request(db, req_unc, "agent")
    approvals.decide(db, aid2, "approve", "owner", "approved for merge")
    approvals.claim_atomic(
        db, aid2, kind="merge", repository=REPO, pin="sha_unc_1", subject_id=11,
        branch="nexus/fix/11", commit_sha="sha_unc_1", parent_sha="p1",
        base_sha="b1", diff_hash="d1",
    )
    approvals.mark_uncertain(db, aid2, error="timeout")
    with pytest.raises(approvals.ApprovalError, match="uncertain"):
        approvals.request(db, req_unc, "agent")


def test_f02_e0d6b1f5_trigger_upgrade_is_applied(tmp_path: Path) -> None:
    """An existing SQLite DB with the older e0d6b1f5 trigger receives hardened triggers."""
    db_file = tmp_path / "e0d6.db"
    db = Database(f"sqlite:///{db_file.as_posix()}")
    db.create_all()
    db.dispose()

    # Replace trigger with the older permissive version from e0d6b1f5
    con = sqlite3.connect(db_file)
    con.execute("DROP TRIGGER IF EXISTS trg_approvals_immutable_lifecycle")
    con.execute("DROP TRIGGER IF EXISTS trg_approvals_immutable_pins")
    con.execute(
        "CREATE TRIGGER trg_approvals_immutable_pins BEFORE UPDATE ON approvals "
        "WHEN OLD.status != 'pending' AND NEW.commit_sha != OLD.commit_sha "
        "BEGIN SELECT RAISE(ABORT, 'old trigger'); END"
    )
    con.commit()
    con.close()

    upgraded = Database(f"sqlite:///{db_file.as_posix()}")
    upgraded.create_all()
    upgraded.create_all()  # idempotent
    test_f02_sql_triggers_block_status_rollback_pending_mutation_and_expiry_extend(upgraded)
    upgraded.dispose()


def test_f07_null_bindings_cannot_wildcard_match_and_expired_requeue_denied(
    tmp_path: Path, db: Database
) -> None:
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_null", subject_id=14, title="Underpinned",
    ), "agent")
    approvals.decide(db, aid, "approve", "owner", "approved legacy style")

    # Claiming with full target bindings against NULL DB columns must fail
    assert approvals.claim_atomic(
        db, aid, kind="open_pr", repository=REPO, pin="sha_null", subject_id=14,
        branch="nexus/fix/999", commit_sha="sha_null", parent_sha="ANY",
        base_sha="ANY", diff_hash="ANY",
    ) is None
    pol = AutonomyPolicy(settings_for(tmp_path), db)
    assert pol.approved(
        "open_pr", REPO, "sha_null", branch="nexus/fix/999", commit_sha="sha_null",
        parent_sha="ANY", base_sha="ANY", diff_hash="ANY",
    ) is None

    # Expired executing approval passed to requeue_rate_limited must become expired, not approved
    aid2, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="sha_requeue_exp", subject_id=15,
        branch="nexus/fix/15", commit_sha="sha_requeue_exp", parent_sha="p1",
        base_sha="b1", diff_hash="d1", title="Requeue expiry",
    ), "agent")
    approvals.decide(db, aid2, "approve", "owner", "approved")
    approvals.claim_atomic(
        db, aid2, kind="open_pr", repository=REPO, pin="sha_requeue_exp", subject_id=15,
        branch="nexus/fix/15", commit_sha="sha_requeue_exp", parent_sha="p1",
        base_sha="b1", diff_hash="d1",
    )
    with db.session() as s:
        row = s.get(Approval, aid2)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    approvals.requeue_rate_limited(db, aid2, "429")
    assert approvals.get(db, aid2)["status"] == "expired"  # type: ignore[index]


# ---------------------------------------------------------------- F-03 & F-08: GitHubWriter Guards
@pytest.mark.anyio
async def test_f03_f08_every_writer_method_enforces_audit_branch_push_and_comment_audit(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"calc.py": BUGGY})
    with db.session() as s:
        s.add(Repository(
            id=21, full_name=REPO, name="app-one", owner=OWNER, html_url=f"https://g/{REPO}",
            visibility="public", is_private=False, is_fork=False, is_archived=False,
            default_branch="main", can_push=True,
        ))
        audit.append(s, "test", "init", REPO, {})

    # 1. Tamper audit chain and verify ALL writer mutations fail closed with 0 writes
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE audit_logs SET details = :d WHERE id = 1"),
                     {"d": '{"tampered":true}'})
    s_bp = _enable_branch_push_settings(tmp_path, db, REPO)
    async with writer_for(remote, s_bp, db) as w:
        for call in (
            lambda: w.create_private_repository("new-repo", "desc"),
            lambda: w.create_feature_branch(REPO, "nexus/fix/a", base, "main"),
            lambda: w.create_branch(REPO, "nexus/fix/a", base, "main"),
            lambda: w.commit_files(REPO, "nexus/fix/a", "main", base, {"calc.py": FIXED}, "m"),
            lambda: w.delete_branch(REPO, "nexus/fix/a", "main", authorized=True),
            lambda: w.open_pull_request(REPO, "nexus/fix/a", "main", "t", "b"),
            lambda: w.comment(REPO, 1, "comment"),
            lambda: w.merge_pull_request(REPO, 1, base, "m"),
        ):
            with pytest.raises(PolicyViolation):
                await call()
    assert remote.writes() == []

    # 2. Fresh DB: write_allowlist + branch_push_enabled=false / Mode 1 must block commit_files
    db2 = Database(f"sqlite:///{(tmp_path / 'fresh_writer.db').as_posix()}")
    db2.create_all()
    try:
        with db2.session() as s:
            s.add(Repository(
                id=22, full_name=REPO, name="app-one", owner=OWNER, html_url=f"https://g/{REPO}",
                visibility="public", is_private=False, is_fork=False, is_archived=False,
                default_branch="main", can_push=True,
            ))
        remote.repos[REPO].refs["nexus/fix/existing"] = base
        s_disabled = settings_for(
            tmp_path, NEXUS_WRITE_ALLOWLIST="app-one", NEXUS_BRANCH_PUSH_ENABLED="false"
        )
        async with writer_for(remote, s_disabled, db2) as w2:
            with pytest.raises(PolicyViolation, match="branch pushing is disabled"):
                await w2.create_feature_branch(REPO, "nexus/fix/newbranch", base, "main")
            with pytest.raises(PolicyViolation, match="branch pushing is disabled"):
                await w2.commit_files(
                    REPO, "nexus/fix/existing", "main", base, {"calc.py": FIXED}, "m"
                )
        s_mode1 = settings_for(
            tmp_path,
            NEXUS_WRITE_ALLOWLIST="app-one",
            NEXUS_BRANCH_PUSH_ENABLED="true",
            NEXUS_AUTONOMY_MODE="1",
        )
        async with writer_for(remote, s_mode1, db2) as w3:
            with pytest.raises(PolicyViolation, match="branch_push"):
                await w3.commit_files(
                    REPO, "nexus/fix/existing", "main", base, {"calc.py": FIXED}, "m"
                )

        # 3. Valid comment() emits github.comment audit entry
        s_ok = fixture_settings_for(tmp_path, NEXUS_WRITE_ALLOWLIST="app-one")
        remote.add_repo(REPO, {"calc.py": BUGGY})
        async with writer_for(remote, s_ok, db2) as w4:
            await w4.comment(REPO, 1, "audit tracked comment")
        assert WritePolicy(s_ok, db2).has_audit_event("github.comment", REPO, number=1)
    finally:
        db2.dispose()


# ------------------------------------------------------------------ F-06: Repo-wide Uncertainty
@pytest.mark.anyio
async def test_f06_uncertain_repo_blocks_other_jobs_and_rejects_empty_msg_foreign_commit(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    j1, _ = _seed_proposed_job(db, remote, REPO, "j1", repo_id=31)
    j2, _ = _seed_proposed_job(db, remote, REPO, "j2", repo_id=31)
    j_other, _ = _seed_proposed_job(db, remote, REPO_TWO, "j3", repo_id=32)
    settings = _enable_branch_push_settings(tmp_path, db, REPO, REPO_TWO)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        async def fail_commit(*_a: Any, **_k: Any) -> Any:
            raise ConnectionResetError("crash after branch create")

        monkeypatch.setattr(w, "commit_files", fail_commit)
        unc = await repair_service.push_feature_branch(settings, db, j1, writer=w, reader=r)
        assert unc.status == "uncertain" and unc.operation_id
        rec = await repair_service.reconcile_operation_intent(db, r, unc.operation_id)
        assert rec["status"] == "reconciliation_required"

        # Different job on SAME repo must be blocked while unresolved uncertain/reconcil exists
        with pytest.raises(repair_service.RepairError, match="reconcile"):
            await repair_service.push_feature_branch(settings, db, j2, writer=w, reader=r)

        # Unrelated repo still pushes normally
        monkeypatch.undo()
        ok_other = await repair_service.push_feature_branch(
            settings, db, j_other, writer=w, reader=r
        )
        assert ok_other.status == "branch_pushed"

        # Empty-message foreign commit with matching base_sha must NOT reconcile as succeeded
        base1 = remote.repos[REPO].refs["main"]
        remote.repos[REPO].refs["nexus/fix/foreign"] = "f" * 40
        remote.repos[REPO].commits["f" * 40] = {
            "tree": remote.repos[REPO].commits[base1]["tree"],
            "parents": [base1],
            "message": "",
        }
        with db.session() as s:
            s.add(OperationIntent(
                operation_id="op_foreign", kind="branch_push", status="uncertain",
                repository=REPO, job_id=j1, branch="nexus/fix/foreign",
                base_sha=base1, parent_sha=base1, diff_hash="expected",
            ))
        rec_f = await repair_service.reconcile_operation_intent(db, r, "op_foreign")
        assert rec_f["status"] == "reconciliation_required"
        assert rec_f["outcome"] == "foreign_commit_on_branch"


# ------------------------------------------------------------------ F-04: Protection Rulesets & 403
@pytest.mark.anyio
async def test_f04_rulesets_require_protective_rules_org_parents_and_403_ratelimit(
    tmp_path: Path, db: Database
) -> None:
    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN)
    settings = settings_for(tmp_path)
    AutonomyPolicy(settings, db).set_repository(
        f"{OWNER}/priv", "owner", "waive private protection",
        fields={"allow_unprotected_default_branch": True},
    )

    # 1. Non-protective ruleset (commit_message_pattern / empty rules) must fail closed
    def h_weak_rs(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == f"/repos/{OWNER}/pub":
            return httpx.Response(200, json={
                "full_name": f"{OWNER}/pub", "private": False, "fork": False,
                "archived": False, "disabled": False, "default_branch": "trunk",
                "permissions": {"push": True},
            })
        if p == f"/repos/{OWNER}/pub/branches/trunk":
            return httpx.Response(200, json={"commit": {"sha": "s1"}})
        if p == f"/repos/{OWNER}/pub/branches/trunk/protection":
            return httpx.Response(404)
        if p == f"/repos/{OWNER}/pub/rules/branches/trunk":
            return httpx.Response(200, json=[])
        if p == f"/repos/{OWNER}/pub/rulesets":
            assert req.url.params.get("includes_parents") == "true"
            return httpx.Response(200, json=[{
                "id": 9, "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": "commit_message_pattern"}],
            }])
        return httpx.Response(404)

    async with GitHubClient(cred, transport=httpx.MockTransport(h_weak_rs)) as cl:
        rep_weak = await verify_live_protection(cl, settings, db, f"{OWNER}/pub", "nexus/fix/1")
        assert rep_weak.verified is False and rep_weak.status == "unprotected_default_branch"

    # 1b. Ruleset with glob exclusion covering default branch must NOT protect
    def h_glob_excl_rs(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == f"/repos/{OWNER}/pub":
            return httpx.Response(200, json={
                "full_name": f"{OWNER}/pub", "private": False, "fork": False,
                "archived": False, "disabled": False, "default_branch": "main",
                "permissions": {"push": True},
            })
        if p == f"/repos/{OWNER}/pub/branches/main":
            return httpx.Response(200, json={"commit": {"sha": "s1"}})
        if p == f"/repos/{OWNER}/pub/branches/main/protection":
            return httpx.Response(404)
        if p == f"/repos/{OWNER}/pub/rules/branches/main":
            return httpx.Response(200, json=[])
        if p == f"/repos/{OWNER}/pub/rulesets":
            return httpx.Response(200, json=[{
                "id": 10, "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~ALL"], "exclude": ["refs/heads/ma*"]}},
                "rules": [{"type": "deletion"}],
            }])
        return httpx.Response(404)

    async with GitHubClient(cred, transport=httpx.MockTransport(h_glob_excl_rs)) as cl:
        rep_excl = await verify_live_protection(cl, settings, db, f"{OWNER}/pub", "nexus/fix/1")
        assert rep_excl.verified is False and rep_excl.status == "unprotected_default_branch"

    # 2. Organization parent ruleset (only returned when includes_parents=true) via /rulesets/{id}
    def h_org_rs(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == f"/repos/{OWNER}/pub":
            return httpx.Response(200, json={
                "full_name": f"{OWNER}/pub", "private": False, "fork": False,
                "archived": False, "disabled": False, "default_branch": "main",
                "permissions": {"push": True},
            })
        if p == f"/repos/{OWNER}/pub/branches/main":
            return httpx.Response(200, json={"commit": {"sha": "s1"}})
        if p == f"/repos/{OWNER}/pub/branches/main/protection":
            return httpx.Response(404)
        if p == f"/repos/{OWNER}/pub/rules/branches/main":
            return httpx.Response(200, json=[])
        if p == f"/repos/{OWNER}/pub/rulesets":
            if req.url.params.get("includes_parents") != "true":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{
                "id": 77, "enforcement": "active", "source_type": "Organization",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            }])
        if p == f"/repos/{OWNER}/pub/rulesets/77":
            return httpx.Response(200, json={
                "id": 77, "enforcement": "active",
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
            })
        return httpx.Response(404)

    async with GitHubClient(cred, transport=httpx.MockTransport(h_org_rs)) as cl:
        rep_org = await verify_live_protection(cl, settings, db, f"{OWNER}/pub", "nexus/fix/1")
        assert rep_org.verified is True and rep_org.default_protected is True

    # 3. 403 RateLimitExhausted on waived private repo must raise ProtectionError (never waive!)
    def h_rl_403(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == f"/repos/{OWNER}/priv":
            return httpx.Response(200, json={
                "full_name": f"{OWNER}/priv", "private": True, "fork": False,
                "archived": False, "disabled": False, "default_branch": "main",
                "permissions": {"push": True},
            })
        if p == f"/repos/{OWNER}/priv/branches/main":
            return httpx.Response(200, json={"commit": {"sha": "s1"}})
        if p.endswith("/protection") or p.endswith("/rulesets"):
            return httpx.Response(
                403, headers={"x-ratelimit-remaining": "0"},
                json={"message": "API rate limit exceeded"},
            )
        if "/rules/branches/" in p:
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with GitHubClient(
        cred, transport=httpx.MockTransport(h_rl_403),
        sleep=lambda _: asyncio.sleep(0), max_attempts=1,
    ) as cl:
        with pytest.raises(ProtectionError):
            await verify_live_protection(cl, settings, db, f"{OWNER}/priv", "nexus/fix/1")

    # 4. Plan 403 (non-rate-limit) on waived private repo still honors explicit audited waiver
    def h_plan_403(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == f"/repos/{OWNER}/priv":
            return httpx.Response(200, json={
                "full_name": f"{OWNER}/priv", "private": True, "fork": False,
                "archived": False, "disabled": False, "default_branch": "main",
                "permissions": {"push": True},
            })
        if p == f"/repos/{OWNER}/priv/branches/main":
            return httpx.Response(200, json={"commit": {"sha": "s1"}})
        if p.endswith("/protection"):
            return httpx.Response(403, json={"message": "Upgrade to GitHub Pro"})
        if "/rules/branches/" in p:
            return httpx.Response(200, json=[])
        if p.endswith("/rulesets"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async with GitHubClient(cred, transport=httpx.MockTransport(h_plan_403)) as cl:
        rep_waived = await verify_live_protection(cl, settings, db, f"{OWNER}/priv", "nexus/fix/1")
        assert rep_waived.verified is True and rep_waived.status == "waived_unprotected_private"


# ------------------------------------------------------------------ F-05: Verification Evidence
def test_f05_omitted_secret_scan_and_masked_shell_and_package_json_fail() -> None:
    steps = [_valid_step("ruff:."), _valid_step("bandit:."), _valid_step("pytest:.")]
    ok_missing_sec, ev_sec, reasons_sec = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=steps,
        base_sha="b" * 40,
        diff_hash="d" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta=None,
    )
    assert not ok_missing_sec and not ev_sec["passed"]
    assert any("secrets:." in r for r in reasons_sec)

    # Empty secret_scan_meta without exit_code/timestamps must also fail
    ok_empty_meta, _, _ = build_verification_evidence(
        profile=_PY_PROFILE,
        steps=steps,
        base_sha="b" * 40,
        diff_hash="d" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta={},
    )
    assert not ok_empty_meta

    sr = StepResult("pytest:.", 0, "ok", "", False, 0.1, False)
    for bad_cmd in ("pytest --exit-zero", "pytest || true", "pytest ||true", "pytest ; true",
                    "pytest || :", "pytest || exit 0"):
        valid, _err, masked = validate_step_output(sr, bad_cmd)
        assert valid is False and masked is True, bad_cmd

    # Unmasked normal commands must not false-positive
    ok_cmd, _, masked_norm = validate_step_output(sr, "cd '.' && npm run 'test' 2>&1")
    assert ok_cmd is True and masked_norm is False

    # package.json masked scripts caught in node_steps & build_verification_evidence
    node_proj = NodeProject(
        path=".", package_manager="npm", has_lockfile=True,
        scripts={"test": "vitest run ||true", "build": "vite build ; true"},
        has_typescript=True, has_tsconfig=True, has_eslint=True, test_runner="vitest",
    )
    nsteps = {s.name: s for s in node_steps(node_proj, deep=True)}
    v_test = validate_step_output(
        StepResult("node-test:.", 0, "ok", "", False, 0.1, False),
        nsteps["node-test:."].script,
        underlying_script=node_proj.scripts["test"],
    )
    assert v_test[0] is False and v_test[2] is True

    node_profile = {"node": [{
        "path": ".", "package_manager": "npm", "has_lockfile": True,
        "scripts": dict(node_proj.scripts), "has_typescript": True,
        "has_tsconfig": True, "has_eslint": True, "test_runner": "vitest",
    }]}
    now = datetime.now(UTC).isoformat()
    ok_pkg, _, reasons_pkg = build_verification_evidence(
        profile=node_profile,
        steps=[
            _valid_step("npm-audit:."), _valid_step("eslint:."), _valid_step("tsc:."),
            _valid_step("node-test:."), _valid_step("node-build:."),
        ],
        base_sha="b" * 40,
        diff_hash="d" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta={"exit_code": 0, "output_valid": True, "started_at": now,
                          "completed_at": now},
    )
    assert not ok_pkg and any("masked" in r for r in reasons_pkg)


# ---------------------------------------------------------------- F-09: Fail-Closed Config Defaults
def test_f09_settings_fail_closed_defaults(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("", encoding="utf-8")
    s = Settings.load(env={"NEXUS_GITHUB_OWNER": OWNER, "NEXUS_DATA_DIR": str(tmp_path)},
                      root=tmp_path)
    assert s.branch_push_enabled is False
    assert s.branch_push_scope == "allowlist"
    assert s.branch_push_require_protected_default is True
    assert s.fixture_mode_enabled is False
    assert s.auto_open_pr is False
    assert s.auto_merge is False
    assert s.allow_auto_branch_delete is False
    assert s.snapshot_publish is False
    assert s.write_allowlist == ()
