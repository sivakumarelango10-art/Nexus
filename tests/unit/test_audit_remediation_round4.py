"""Round-4 security remediation regression tests for P0/P1/P2 findings."""

from __future__ import annotations

import asyncio
import sqlite3
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from nexus import audit, cli
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.core.policy import PolicyViolation
from nexus.creator import service as creator_service
from nexus.creator.service import (
    CreatorError,
    create_project,
    request_creation,
    score_idea,
)
from nexus.creator.templates import render
from nexus.db.models import Approval, OperationIntent, ProjectIdea, RepairJob, ScanFinding
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted
from nexus.github.writer import GitHubWriter
from nexus.orchestrator.queue import ClaimedJob
from nexus.orchestrator.worker import h_approval, run_worker
from nexus.repair import service as repair_service
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_audit_remediation_round3 import _push_and_approve_open_pr, _seed_pr_stage
from tests.unit.test_repair import FakeRouter, reader_for, settings_for, writer_for

REPO_ONE = f"{OWNER}/app-one"
IDEA = {
    "name": "habit-forge",
    "title": "Habit Forge",
    "problem": "Track habits offline.",
    "audience": "students",
    "features": ["streaks", "reminders"],
    "roadmap": ["MVP", "sync"],
    "template": "python-cli",
    "usefulness": 5,
    "novelty": 4,
    "portfolio_fit": 4,
    "difficulty": 2,
}


class _FakeServices:
    def __init__(self, settings: Any, db: Database, writer: Any, reader: Any) -> None:
        self.settings = settings
        self.db = db
        self._writer = writer
        self._reader = reader

    async def writer(self) -> Any:
        return self._writer

    async def reader(self) -> Any:
        return self._reader

    async def aclose(self) -> None:
        return None


def _claimed_approval_job(approval_id: int, job_id: int = 1) -> ClaimedJob:
    return ClaimedJob(job_id, "approval", f"approval#{approval_id}", {"approval_id": approval_id},
                      1, {})


async def _seed_approved_idea(
    tmp_path: Path,
    db: Database,
    *,
    idea: dict[str, Any] | None = None,
    max_repos_per_week: int = 10,
) -> tuple[Any, int, int, str]:
    settings = settings_for(tmp_path, NEXUS_MAX_NEW_REPOS_PER_WEEK=str(max_repos_per_week))
    router = FakeRouter([{"ideas": [idea or IDEA]}])
    [idea_id] = await creator_service.generate_ideas(router, db)  # type: ignore[arg-type]
    ap_id = request_creation(db, settings, idea_id)
    approvals.decide(db, ap_id, "approve", "owner", "approved create_repo for round4 test")
    with db.session() as s:
        row = s.get(ProjectIdea, idea_id)
        assert row is not None
        full = f"{OWNER}/{row.name}"
    return settings, idea_id, ap_id, full


# ------------------------------------------------------------------ P0: worker & CLI create_repo
@pytest.mark.anyio
async def test_r4_p0_worker_create_repo_execution_and_replay_blocked(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path, db)
    files = render("python-cli", score_idea(IDEA, []).idea)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        # Direct create_project without claimed approval & OperationIntent must be refused
        with pytest.raises(PolicyViolation, match="atomically claimed approval"):
            await create_project(db, idea_id, writer=w, reader=r)
        with pytest.raises(PolicyViolation, match="not validly claimed"):
            await create_project(db, idea_id, writer=w, reader=r, claimed_approval_id=ap_id)
        with pytest.raises(PolicyViolation, match="atomically claimed approval"):
            await w.create_private_repository("habit-forge", "Habit Forge")
        assert remote.writes() == []

        sv = _FakeServices(settings, db, w, r)
        out = await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]
        assert out["ok"] is True
        assert out["status"] == "created"
        assert out["repository"] == full
        op_id = str(out["operation_id"])

        # Replay via worker or approvals.request must fail closed with zero extra writes
        replay = await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]
        assert replay == {"status": "skipped", "reason": "approval is executed"}

    assert sorted(remote.files_at(full, "main")) == sorted(files)
    assert len([m for m, p, _b in remote.requests if m == "POST" and p == "/user/repos"]) == 1

    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == op_id)
        ).first()
        pi = s.get(ProjectIdea, idea_id)
        assert ap is not None and ap.status == "executed" and ap.claimed_at is not None
        assert ir is not None and ir.status == "succeeded" and ir.audit_event_id is not None
        assert ir.commit_sha and ir.result.get("scaffolded") is True
        assert pi is not None and pi.status == "created" and pi.repo_full_name == full
        vr = audit.verify(s)
        assert vr.ok is True and vr.entries >= 3

    with pytest.raises(CreatorError, match="not a proposed idea"):
        request_creation(db, settings, idea_id)
    with pytest.raises(ApprovalError, match="executed"):
        approvals.request(db, ApprovalRequest(
            kind="create_repo", repository=full, pin="habit-forge", subject_id=idea_id,
            title="replay create_repo",
        ), "creator")


@pytest.mark.anyio
async def test_r4_p0_cli_creator_create_repo_execution_and_guards(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings = settings_for(tmp_path)
    router = FakeRouter([{"ideas": [IDEA]}])
    [idea_id] = await creator_service.generate_ideas(router, db)  # type: ignore[arg-type]
    full = f"{OWNER}/habit-forge"

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        monkeypatch.setattr(
            "nexus.orchestrator.worker.Services",
            lambda cfg, database: _FakeServices(cfg, database, w, r),
        )
        # 1. Pending approval -> exit 3, zero GitHub writes
        rc_pending = await cli._creator(  # noqa: SLF001
            settings, db, Namespace(command="create", idea=idea_id)
        )
        assert rc_pending == 3
        assert remote.writes() == []

        ap_row = approvals.find(db, "create_repo", full, "habit-forge")
        assert ap_row is not None
        approvals.decide(db, ap_row["id"], "approve", "owner", "approved via CLI")

        # 2. Approved -> creates repo atomically via shared create_approved_project
        rc_ok = await cli._creator(  # noqa: SLF001
            settings, db, Namespace(command="create", idea=idea_id)
        )
        assert rc_ok == 0
        assert len([p for m, p, _b in remote.requests if m == "POST" and p == "/user/repos"]) == 1

        # 3. Subsequent attempt cannot claim or replay
        rc_replay = await cli._creator(  # noqa: SLF001
            settings, db, Namespace(command="create", idea=idea_id)
        )
        assert rc_replay != 0
        assert len([p for m, p, _b in remote.requests if m == "POST" and p == "/user/repos"]) == 1

    with db.session() as s:
        ap = s.get(Approval, ap_row["id"])
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.approval_id == ap_row["id"])
        ).first()
        pi = s.get(ProjectIdea, idea_id)
        assert ap is not None and ap.status == "executed"
        assert ir is not None and ir.status == "succeeded"
        assert pi is not None and pi.status == "created" and pi.repo_full_name == full

    # 4. Separate idea hitting HTTP 429 on POST /user/repos returns exit 4 & requeues cleanly,
    #    then succeeds cleanly on retry; 502 timeout returns exit 5 & stays uncertain.
    settings_rl = settings_for(tmp_path, NEXUS_MAX_NEW_REPOS_PER_WEEK="10")
    router2 = FakeRouter([{"ideas": [{**IDEA, "name": "cli-retry-repo"},
                                     {**IDEA, "name": "cli-502-repo"}]}])
    [idea_rl, idea_502] = await creator_service.generate_ideas(router2, db)  # type: ignore[arg-type]
    ap_rl = request_creation(db, settings_rl, idea_rl)
    approvals.decide(db, ap_rl, "approve", "owner", "approved CLI retry repo")
    remote.inject.append((
        "POST", r"^/user/repos$",
        httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "rate limit"}),
    ))
    async with writer_for(remote, settings_rl, db) as w_rl, reader_for(remote) as r_rl:
        monkeypatch.setattr(
            "nexus.orchestrator.worker.Services",
            lambda cfg, database: _FakeServices(cfg, database, w_rl, r_rl),
        )
        assert await cli._creator(  # noqa: SLF001
            settings_rl, db, Namespace(command="create", idea=idea_rl)
        ) == 4
        assert approvals.get(db, ap_rl)["status"] == "approved"  # type: ignore[index]
        assert await cli._creator(  # noqa: SLF001
            settings_rl, db, Namespace(command="create", idea=idea_rl)
        ) == 0

        ap_502 = request_creation(db, settings_rl, idea_502)
        approvals.decide(db, ap_502, "approve", "owner", "approved CLI 502 repo")
        remote.inject.append((
            "POST", r"^/user/repos$",
            httpx.Response(502, json={"message": "Bad Gateway"}),
        ))
        assert await cli._creator(  # noqa: SLF001
            settings_rl, db, Namespace(command="create", idea=idea_502)
        ) == 5
        assert approvals.get(db, ap_502)["status"] == "uncertain"  # type: ignore[index]


@pytest.mark.anyio
async def test_r4_p0_concurrent_worker_and_cli_create_repo_single_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "concurrent_create.db"
    db = Database(f"sqlite:///{db_path.as_posix()}")
    db.create_all()
    try:
        settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path, db)
        remote = FakeRemote()

        async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
            monkeypatch.setattr(
                "nexus.orchestrator.worker.Services",
                lambda cfg, database: _FakeServices(cfg, database, w, r),
            )
            sv = _FakeServices(settings, db, w, r)

            def _thread_worker(_i: int) -> dict[str, Any]:
                async def _run() -> dict[str, Any]:
                    local_db = Database(f"sqlite:///{db_path.as_posix()}")
                    try:
                        async with (
                            writer_for(remote, settings, local_db) as lw,
                            reader_for(remote) as lr,
                        ):
                            local_sv = _FakeServices(settings, local_db, lw, lr)
                            return await h_approval(
                                local_sv, _claimed_approval_job(ap_id)  # type: ignore[arg-type]
                            )
                    finally:
                        local_db.dispose()

                return asyncio.run(_run())

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(_thread_worker, range(4)))

            # Additional CLI attempt also sees executed/blocked, never creates second repo
            cli_rc = await cli._creator(  # noqa: SLF001
                settings, db, Namespace(command="create", idea=idea_id)
            )
            assert cli_rc != 0
            # Direct worker retry also skips
            extra = await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]
            assert extra["status"] == "skipped"

        winners = [o for o in outcomes if o.get("status") == "created"]
        skipped = [o for o in outcomes if o.get("status") == "skipped"]
        assert len(winners) == 1 and len(skipped) == 3
        assert len([p for m, p, _b in remote.requests if m == "POST" and p == "/user/repos"]) == 1
        assert full in remote.repos
    finally:
        db.dispose()


# ------------------------------------------------------------------ P0: Crash & reconcile
@pytest.mark.anyio
async def test_r4_p0_crash_after_repo_creation_and_scaffold_reconciliation(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Scenario A: crash right after POST /user/repos during ref_sha (repo exists without scaffold)
    remote_a = FakeRemote()
    settings_a, idea_a, ap_a, full_a = await _seed_approved_idea(
        tmp_path / "a", db, idea={**IDEA, "name": "crash-ref-a"}
    )
    async with writer_for(remote_a, settings_a, db) as w, reader_for(remote_a) as r:
        async def boom_ref_sha(_full_name: str, _branch: str) -> str | None:
            raise RuntimeError("simulated worker crash right after repo creation")

        monkeypatch.setattr(w, "ref_sha", boom_ref_sha)
        sv = _FakeServices(settings_a, db, w, r)
        out_a = await h_approval(sv, _claimed_approval_job(ap_a))  # type: ignore[arg-type]
        assert out_a["status"] == "uncertain"

    with db.session() as s:
        ap = s.get(Approval, ap_a)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_a)).first()
        pi = s.get(ProjectIdea, idea_a)
        assert ap is not None and ap.status == "uncertain"
        assert ir is not None and ir.status == "uncertain" and ir.result.get("repo_created") is True
        # Never mark ProjectIdea rejected if remote repo may already exist
        assert pi is not None and pi.status == "proposed"
        op_a = ir.operation_id

    # Retrying via CLI or worker cannot create a duplicate repo while uncertain
    async with writer_for(remote_a, settings_a, db) as w, reader_for(remote_a) as r:
        monkeypatch.setattr(
            "nexus.orchestrator.worker.Services",
            lambda cfg, database: _FakeServices(cfg, database, w, r),
        )
        assert await cli._creator(  # noqa: SLF001
            settings_a, db, Namespace(command="create", idea=idea_a)
        ) == 2
        rec_a = await repair_service.reconcile_operation_intent(db, r, op_a)
        assert rec_a["status"] == "reconciliation_required"
        assert rec_a["outcome"] == "repo_created_scaffold_incomplete"

    # Scenario B: PATCH /git/refs/heads/main returns 504 AFTER ref updated remotely (false timeout)
    remote_b = FakeRemote()
    settings_b, idea_b, ap_b, full_b = await _seed_approved_idea(
        tmp_path / "b", db, idea={**IDEA, "name": "crash-patch-b"}
    )
    async with writer_for(remote_b, settings_b, db) as w, reader_for(remote_b) as r:
        orig_commit = w.commit_files

        async def patch_timeout(
            full_name: str, branch: str, default_branch: str, expected_head: str,
            files: dict[str, str | None], message: str,
        ) -> Any:
            await orig_commit(full_name, branch, default_branch, expected_head, files, message)
            raise GitHubError(504, "Gateway Timeout", f"/repos/{full_name}/git/refs/heads/{branch}")

        monkeypatch.setattr(w, "commit_files", patch_timeout)
        sv_b = _FakeServices(settings_b, db, w, r)
        out_b = await h_approval(sv_b, _claimed_approval_job(ap_b))  # type: ignore[arg-type]
        assert out_b["status"] == "uncertain"

    with db.session() as s:
        ir_b = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_b)).first()
        assert ir_b is not None
        op_b = ir_b.operation_id

    async with reader_for(remote_b) as r:
        rec_b = await repair_service.reconcile_operation_intent(db, r, op_b)
        assert rec_b["status"] == "succeeded"
        assert rec_b["outcome"] == "matched_scaffold"

    with db.session() as s:
        ap = s.get(Approval, ap_b)
        pi = s.get(ProjectIdea, idea_b)
        assert ap is not None and ap.status == "executed"
        assert pi is not None and pi.status == "created" and pi.repo_full_name == full_b


@pytest.mark.anyio
async def test_r4_p0_cancellation_and_network_timeouts_never_reject_or_duplicate(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Cancellation right after repo creation
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path / "cancel", db)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        async def cancel_commit(*_args: Any, **_kwargs: Any) -> Any:
            raise asyncio.CancelledError("worker stopping on Ctrl+C")

        monkeypatch.setattr(w, "commit_files", cancel_commit)
        sv = _FakeServices(settings, db, w, r)
        with pytest.raises(asyncio.CancelledError):
            await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]

    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_id)).first()
        pi = s.get(ProjectIdea, idea_id)
        assert ap is not None and ap.status == "uncertain"
        assert ir is not None and ir.status == "uncertain" and ir.result.get("repo_created") is True
        assert pi is not None and pi.status == "proposed"

    # GitHub 502 / network timeout on POST /user/repos -> uncertain until 404 reconciled
    remote_502 = FakeRemote()
    remote_502.inject.append((
        "POST",
        r"^/user/repos$",
        httpx.Response(502, json={"message": "Bad Gateway"}),
    ))
    settings2, idea2, ap2, full2 = await _seed_approved_idea(
        tmp_path / "b502", db, idea={**IDEA, "name": "repo-502-case"}
    )
    async with writer_for(remote_502, settings2, db) as w2, reader_for(remote_502) as r2:
        sv2 = _FakeServices(settings2, db, w2, r2)
        out2 = await h_approval(sv2, _claimed_approval_job(ap2))  # type: ignore[arg-type]
        assert out2["status"] == "uncertain"
        assert approvals.get(db, ap2)["status"] == "uncertain"  # type: ignore[index]
        # Repo absent -> reconciliation sees 404 and marks failed (not created/rejected)
        with db.session() as s2:
            ir2 = s2.scalars(
                select(OperationIntent).where(OperationIntent.approval_id == ap2)
            ).first()
            op2_id = ir2.operation_id if ir2 is not None else ""
        rec2 = await repair_service.reconcile_operation_intent(db, r2, op2_id)
        assert rec2["status"] == "failed" and rec2["outcome"] == "repo_absent"
    assert approvals.get(db, ap2)["status"] == "failed"  # type: ignore[index]
    with db.session() as s:
        pi2 = s.get(ProjectIdea, idea2)
        assert pi2 is not None and pi2.status == "proposed"

    # Transport timeout (ReadTimeout) -> GitHubError(0) -> uncertain
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/user/repos":
            raise httpx.ReadTimeout("timed out sending POST /user/repos", request=request)
        return remote_502.handle(request)

    settings3, idea3, ap3, _full3 = await _seed_approved_idea(
        tmp_path / "to", db, idea={**IDEA, "name": "repo-timeout-case"}
    )
    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    async with (
        GitHubWriter(
            cred, repair_service.WritePolicy(settings3, db), db,
            transport=httpx.MockTransport(timeout_handler),
        ) as w3,
        reader_for(remote_502) as r3,
    ):
        sv3 = _FakeServices(settings3, db, w3, r3)
        out3 = await h_approval(sv3, _claimed_approval_job(ap3))  # type: ignore[arg-type]
        assert out3["status"] == "uncertain"
        assert approvals.get(db, ap3)["status"] == "uncertain"  # type: ignore[index]


@pytest.mark.anyio
async def test_r4_p0_worker_restart_reconciles_stale_executing_and_validates_repo_state(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path / "w1", db)
    files = render("python-cli", score_idea(IDEA, []).idea)
    file_hashes = {
        f["path"]: str(f["sha256"]) for f in creator_service.file_manifest(files)
    }
    op_id = "op-stale-exec-match"
    claimed = approvals.claim_atomic(
        db, ap_id, kind="create_repo", repository=full, pin="habit-forge", subject_id=idea_id,
        intent_operation_id=op_id,
        intent_payload={
            "idea_id": idea_id, "name": "habit-forge", "template": "python-cli",
            "manifest_sha256": creator_service.manifest_sha256(files),
            "file_hashes": file_hashes,
        },
    )
    assert claimed is not None

    # Create remote repo matching exact owner, private=True, and NEXUS scaffold commit
    base_sha = remote.add_repo(full, {"README.md": "# habit-forge\n"})
    tree_sha = f"{base_sha[:8]}_scaffold_tree"
    remote.repos[full].trees[tree_sha] = dict(files)
    commit_sha = f"{base_sha[:8]}_scaffold_commit"
    remote.repos[full].commits[commit_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "chore: starter project scaffolded by NEXUS AI",
    }
    remote.repos[full].refs["main"] = commit_sha

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        sv = _FakeServices(settings, db, w, r)
        # Worker restarts (with STOP inactive on tmp settings): recovers stale executing op cleanly
        await run_worker(settings, db, max_jobs=0, services=sv)  # type: ignore[arg-type]

    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.operation_id == op_id)).first()
        pi = s.get(ProjectIdea, idea_id)
        assert ap is not None and ap.status == "executed"
        assert ir is not None and ir.status == "succeeded"
        assert pi is not None and pi.status == "created" and pi.repo_full_name == full

    # Mismatching remote state (public repo or foreign content) freezes as reconciliation_required
    for case_idx, (bad_name, mutate_fn) in enumerate((
        ("public-repo", lambda rem, fn: setattr(rem.repos[fn], "private", False)),
        ("foreign-files", lambda _rem, _fn: None),
    )):
        settings_bad, idea_bad, ap_bad, full_bad = await _seed_approved_idea(
            tmp_path / f"bad_{case_idx}", db, idea={**IDEA, "name": bad_name}
        )
        files_bad = render("python-cli", score_idea({**IDEA, "name": bad_name}, []).idea)
        bad_hashes = {
            f["path"]: str(f["sha256"]) for f in creator_service.file_manifest(files_bad)
        }
        op_bad = f"op-stale-bad-{case_idx}"
        assert approvals.claim_atomic(
            db, ap_bad, kind="create_repo", repository=full_bad, pin=bad_name, subject_id=idea_bad,
            intent_operation_id=op_bad,
            intent_payload={
                "idea_id": idea_bad, "name": bad_name, "template": "python-cli",
                "manifest_sha256": creator_service.manifest_sha256(files_bad),
                "file_hashes": bad_hashes,
            },
        ) is not None
        tampered_readme = "tampered" if case_idx == 1 else files_bad["README.md"]
        remote.add_repo(full_bad, {**files_bad, "README.md": tampered_readme})
        mutate_fn(remote, full_bad)

        async with reader_for(remote) as r_bad:
            rec_bad = await repair_service.reconcile_operation_intent(db, r_bad, op_bad)
            assert rec_bad["status"] == "reconciliation_required"
        assert approvals.get(db, ap_bad)["status"] == "uncertain"  # type: ignore[index]
        with db.session() as s:
            pi_bad = s.get(ProjectIdea, idea_bad)
            assert pi_bad is not None and pi_bad.status == "proposed"

    # Without reader (offline worker restart), stale executing approval freezes safely to uncertain
    settings_off, idea_off, ap_off, full_off = await _seed_approved_idea(
        tmp_path / "offline", db, idea={**IDEA, "name": "offline-exec"}
    )
    assert approvals.claim_atomic(
        db, ap_off, kind="create_repo", repository=full_off, pin="offline-exec",
        subject_id=idea_off, intent_operation_id="op-offline-stale",
    ) is not None
    rec_off = await repair_service.recover_stale_executing_operations(db, reader=None)
    assert rec_off["frozen"] >= 1
    assert approvals.get(db, ap_off)["status"] == "uncertain"  # type: ignore[index]


@pytest.mark.anyio
async def test_r4_p0_create_repo_rate_limit_requeue_vs_post_create_uncertain(
    tmp_path: Path, db: Database
) -> None:
    # 1. Pre-create rate limit (on POST /user/repos 429) safely requeues -> next attempt succeeds
    remote = FakeRemote()
    remote.inject.append((
        "POST", r"^/user/repos$",
        httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "rate limit"}),
    ))
    settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path / "rl1", db)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        sv = _FakeServices(settings, db, w, r)
        waiting = await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]
        assert waiting["status"] == "waiting"
        assert approvals.get(db, ap_id)["status"] == "approved"  # type: ignore[index]

        done = await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]
        assert done["ok"] is True and done["status"] == "created"
    assert len([p for m, p, _b in remote.requests if m == "POST" and p == "/user/repos"]) == 2

    # 2. Post-create rate limit during scaffold blobs -> stay uncertain (no duplicate repo)
    remote2 = FakeRemote()
    remote2.inject.append((
        "POST", rf"^/repos/{OWNER}/post-rl-repo/git/blobs$",
        httpx.Response(403, json={"message": "You have triggered an abuse detection mechanism."}),
    ))
    settings2, idea2, ap2, full2 = await _seed_approved_idea(
        tmp_path / "rl2", db, idea={**IDEA, "name": "post-rl-repo"}
    )
    async with writer_for(remote2, settings2, db) as w2, reader_for(remote2) as r2:
        sv2 = _FakeServices(settings2, db, w2, r2)
        unc = await h_approval(sv2, _claimed_approval_job(ap2))  # type: ignore[arg-type]
        assert unc["status"] == "uncertain"
        assert approvals.get(db, ap2)["status"] == "uncertain"  # type: ignore[index]
        # Retry blocked immediately, repo NOT duplicated
        skipped = await h_approval(sv2, _claimed_approval_job(ap2))  # type: ignore[arg-type]
        assert skipped["status"] == "skipped"
    assert len([p for m, p, _b in remote2.requests if m == "POST" and p == "/user/repos"]) == 1
    assert full2 in remote2.repos


# ------------------------------------------------------------------ P1: SQLite approval hardening
def test_r4_p1_raw_sql_approval_transition_and_delete_bypasses(tmp_path: Path) -> None:
    db_file = tmp_path / "sql_bypasses.db"
    db = Database(f"sqlite:///{db_file.as_posix()}")
    db.create_all()
    try:
        def _req(pin: str) -> int:
            aid, _ = approvals.request(db, ApprovalRequest(
                kind="create_repo", repository=f"{OWNER}/{pin}", pin=pin, subject_id=1,
                title=f"Create {pin}",
            ), "creator")
            return aid

        ap_pend = _req("pend-bypass")
        ap_decided = _req("decided-ok")
        approvals.decide(db, ap_decided, "approve", "owner", "approved cleanly")

        # Empty / whitespace actor is rejected in Python decide()
        ap_empty_actor = _req("empty-actor")
        with pytest.raises(ApprovalError, match="actor"):
            approvals.decide(db, ap_empty_actor, "approve", "   ", "valid reason")
        # Pending approval cannot mark_executed
        with pytest.raises(ApprovalError, match="pending"):
            approvals.mark_executed(db, ap_pend, {})

        # Independent committed transactions via separate raw sqlite3 connection!
        con = sqlite3.connect(db_file)
        con.execute("PRAGMA foreign_keys = ON")
        try:
            # 1. pending -> approved without decided_by, decided_at, or whitespace decided_by
            for sql_stmt, params in (
                (
                    "UPDATE approvals SET status = 'approved', decided_by = NULL, "
                    "decided_at = '2026-12-01 00:00:00' WHERE id = ?",
                    (ap_pend,),
                ),
                (
                    "UPDATE approvals SET status = 'approved', decided_by = 'hacker', "
                    "decided_at = NULL WHERE id = ?",
                    (ap_pend,),
                ),
                (
                    "UPDATE approvals SET status = 'approved', decided_by = '   ', "
                    "decided_at = '2026-12-01 00:00:00' WHERE id = ?",
                    (ap_pend,),
                ),
                # 2. pending -> executing / executed / failed / uncertain directly
                (
                    "UPDATE approvals SET status = 'executing', "
                    "claimed_at = '2026-12-01 00:00:00' WHERE id = ?",
                    (ap_pend,),
                ),
                (
                    "UPDATE approvals SET status = 'executed', "
                    "executed_at = '2026-12-01 00:00:00' WHERE id = ?",
                    (ap_pend,),
                ),
                (
                    "UPDATE approvals SET status = 'uncertain', "
                    "executed_at = '2026-12-01 00:00:00' WHERE id = ?",
                    (ap_pend,),
                ),
                # 3. approved -> executing without claimed_at
                (
                    "UPDATE approvals SET status = 'executing', "
                    "claimed_at = NULL WHERE id = ?",
                    (ap_decided,),
                ),
                # 4. approved -> pending or rejected
                ("UPDATE approvals SET status = 'pending' WHERE id = ?", (ap_decided,)),
                ("UPDATE approvals SET status = 'rejected' WHERE id = ?", (ap_decided,)),
                # 5. DELETE FROM approvals blocked on pending & approved
                ("DELETE FROM approvals WHERE id = ?", (ap_pend,)),
                ("DELETE FROM approvals WHERE id = ?", (ap_decided,)),
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    con.execute(sql_stmt, params)
                con.rollback()
        finally:
            con.close()

        # Verify state remained intact across independent connections
        assert approvals.get(db, ap_pend)["status"] == "pending"  # type: ignore[index]
        assert approvals.get(db, ap_decided)["status"] == "approved"  # type: ignore[index]

        # Test DELETE block on executing, executed, and uncertain rows too
        ap_exec = _req("exec-del")
        approvals.decide(db, ap_exec, "approve", "owner", "approved")
        assert approvals.claim_atomic(
            db, ap_exec, kind="create_repo", repository=f"{OWNER}/exec-del", pin="exec-del",
            subject_id=1, intent_operation_id="op-exec-del",
        ) is not None
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(text("DELETE FROM approvals WHERE id = :id"), {"id": ap_exec})

        approvals.mark_executed(db, ap_exec, {"repository": f"{OWNER}/exec-del"})
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(text("DELETE FROM approvals WHERE id = :id"), {"id": ap_exec})

        # Un-decided legacy approved row injected with trigger temporarily absent cannot be claimed
        con2 = sqlite3.connect(db_file)
        try:
            con2.execute("DROP TRIGGER IF EXISTS trg_approvals_immutable_lifecycle")
            con2.execute(
                "UPDATE approvals SET status = 'approved', decided_by = NULL, decided_at = NULL "
                "WHERE id = ?",
                (ap_empty_actor,),
            )
            con2.commit()
        finally:
            con2.close()
        db.create_all()  # restores hardened triggers
        assert approvals.claim_atomic(
            db, ap_empty_actor, kind="create_repo", repository=f"{OWNER}/empty-actor",
            pin="empty-actor", subject_id=1, intent_operation_id="op-bad-legacy",
        ) is None
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text(
                    "UPDATE approvals SET status = 'executing', "
                    "claimed_at = '2026-12-01 00:00:00' WHERE id = :id"
                ),
                {"id": ap_empty_actor},
            )
    finally:
        db.dispose()


def test_r4_p1_legitimate_rate_limit_requeue_still_works(db: Database) -> None:
    aid, _ = approvals.request(db, ApprovalRequest(
        kind="create_repo", repository=f"{OWNER}/rl-req", pin="rl-req", subject_id=42,
        title="Create rl-req",
    ), "creator")
    approvals.decide(db, aid, "approve", "owner", "approved")
    assert approvals.claim_atomic(
        db, aid, kind="create_repo", repository=f"{OWNER}/rl-req", pin="rl-req",
        subject_id=42, intent_operation_id="op-rl-req",
    ) is not None
    with db.session() as s:
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == "op-rl-req")
        ).one()
        ir.status = "failed"
        ir.error = "rate_limited: HTTP 429"
    out = approvals.requeue_rate_limited(
        db, aid, "HTTP 429", kind="create_repo", repository=f"{OWNER}/rl-req",
        pin="rl-req", subject_id=42, operation_id="op-rl-req",
    )
    assert out == "approved"
    assert approvals.get(db, aid)["status"] == "approved"  # type: ignore[index]

    # Expired executing rate-limit fallback still transitions cleanly to expired
    with db.session() as s:
        assert approvals.claim_atomic(
            db, aid, kind="create_repo", repository=f"{OWNER}/rl-req", pin="rl-req",
            subject_id=42, intent_operation_id="op-rl-req-2",
        ) is not None
    with db.session() as s:
        ap = s.get(Approval, aid)
        assert ap is not None
        ap.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    out_exp = approvals.requeue_rate_limited(
        db, aid, "HTTP 429", kind="create_repo", repository=f"{OWNER}/rl-req",
        pin="rl-req", subject_id=42, operation_id="op-rl-req-2",
    )
    assert out_exp == "expired"
    assert approvals.get(db, aid)["status"] == "expired"  # type: ignore[index]


# ------------------------------------------------------------------ P2: merge_sha & abuse limits
@pytest.mark.anyio
async def test_r4_p2_reconcile_merged_pr_missing_merge_commit_sha(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, job_id, _, base, _, d_hash, _ = _seed_pr_stage(
        tmp_path, db, remote, "merged_no_sha", base_branch="trunk"
    )
    ap_id, branch, head_sha, _ = await _push_and_approve_open_pr(
        settings, db, remote, job_id, base
    )
    op_id = "op-merged-missing-sha"
    assert approvals.claim_atomic(
        db, ap_id, kind="open_pr", repository=REPO_ONE, pin=head_sha, subject_id=job_id,
        branch=branch, commit_sha=head_sha, parent_sha=base, base_sha=base,
        diff_hash=d_hash, intent_operation_id=op_id, intent_job_id=job_id,
        intent_payload={"base": "trunk"},
    ) is not None
    repair_service._record_uncertain_intent(  # noqa: SLF001
        db, op_id, job_id=job_id, approval_id=ap_id, full_name=REPO_ONE, error="simulated crash"
    )

    merge_sha = "m" * 40

    def list_then_detail_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/repos/{REPO_ONE}/pulls":
            # GitHub list PR endpoint omits "merged" & "merge_commit_sha", returns merged_at!
            return httpx.Response(200, json=[{
                "number": 7,
                "html_url": f"https://github.com/{REPO_ONE}/pull/7",
                "state": "closed",
                "merged_at": "2026-12-01T12:00:00Z",
                "base": {"ref": "trunk"},
                "head": {"ref": branch, "sha": head_sha},
            }])
        if request.method == "GET" and request.url.path == f"/repos/{REPO_ONE}/pulls/7":
            return httpx.Response(200, json={
                "number": 7,
                "html_url": f"https://github.com/{REPO_ONE}/pull/7",
                "state": "closed",
                "merged": True,
                "merged_at": "2026-12-01T12:00:00Z",
                "merge_commit_sha": merge_sha,
                "base": {"ref": "trunk"},
                "head": {"ref": branch, "sha": head_sha},
            })
        return remote.handle(request)

    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with repair_service.GitHubClient(
        cred, transport=httpx.MockTransport(list_then_detail_handler)
    ) as reader:
        rec = await repair_service.reconcile_operation_intent(db, reader, op_id)

    assert rec["status"] == "succeeded"
    assert rec["outcome"] == "closed_merged"
    assert rec["merge_sha"] == merge_sha
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.operation_id == op_id)).one()
        ap = s.get(Approval, ap_id)
        f = s.get(ScanFinding, jr.finding_id) if jr and jr.finding_id else None
        assert jr is not None and jr.status == "merged" and jr.merge_sha == merge_sha
        assert ir.result.get("merge_sha") == merge_sha
        assert ap is not None and ap.status == "executed"
        assert ap.result.get("merge_sha") == merge_sha
        assert f is not None and f.status == "fixed"


@pytest.mark.anyio
async def test_r4_p2_writer_rate_limit_recognizes_abuse_detection_and_429(
    tmp_path: Path, db: Database
) -> None:
    settings = settings_for(tmp_path)
    policy = repair_service.WritePolicy(settings, db)
    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")

    canned = [
        httpx.Response(
            403,
            json={"message": "You have triggered an abuse detection mechanism. Please wait."},
        ),
        httpx.Response(403, text="Abuse detection mechanism triggered without headers"),
        httpx.Response(403, json={"message": "Too many requests from this installation."}),
        httpx.Response(429, text=""),  # 429 without Retry-After header or JSON message
        httpx.Response(403, json={"message": "Resource not accessible by integration"}),
    ]

    def handler(_req: httpx.Request) -> httpx.Response:
        return canned.pop(0)

    async with GitHubWriter(cred, policy, db, transport=httpx.MockTransport(handler)) as writer:
        for _ in range(4):
            with pytest.raises(RateLimitExhausted):
                await writer._call("POST", "/user/repos", {"name": "x"})  # noqa: SLF001
        with pytest.raises(GitHubError) as exc_info:
            await writer._call("POST", "/user/repos", {"name": "x"})  # noqa: SLF001
        assert exc_info.value.status == 403


def test_r4_p1_migration_upgrades_legacy_triggers_adds_no_delete_and_preserves_history(
    tmp_path: Path,
) -> None:
    """Pre-Round4 DB without no-delete/pending->executing guards upgrades idempotently."""
    db_file = tmp_path / "pre_r4.db"
    seed = Database(f"sqlite:///{db_file.as_posix()}")
    seed.create_all()
    aid_pending, _ = approvals.request(seed, ApprovalRequest(
        kind="create_repo", repository=f"{OWNER}/hist-pend", pin="hist-pend", subject_id=1,
        title="Pending Hist",
    ), "creator")
    aid_exec, _ = approvals.request(seed, ApprovalRequest(
        kind="create_repo", repository=f"{OWNER}/hist-exec", pin="hist-exec", subject_id=2,
        title="Exec Hist",
    ), "creator")
    approvals.decide(seed, aid_exec, "approve", "owner", "approved hist")
    approvals.claim_atomic(
        seed, aid_exec, kind="create_repo", repository=f"{OWNER}/hist-exec", pin="hist-exec",
        subject_id=2, intent_operation_id="op-hist-exec",
    )
    approvals.mark_executed(seed, aid_exec, {"repository": f"{OWNER}/hist-exec"})
    seed.dispose()

    # Downgrade triggers to Round-3 state (no trg_approvals_no_delete, old permissive lifecycle)
    con = sqlite3.connect(db_file)
    try:
        con.execute("DROP TRIGGER IF EXISTS trg_approvals_no_delete")
        con.execute("DROP TRIGGER IF EXISTS trg_approvals_immutable_lifecycle")
        con.execute(
            "CREATE TRIGGER trg_approvals_immutable_lifecycle "
            "BEFORE UPDATE ON approvals "
            "WHEN (OLD.status IN ('approved', 'executing') AND NEW.status = 'pending') "
            "BEGIN SELECT RAISE(ABORT, 'round3'); END"
        )
        con.commit()
    finally:
        con.close()

    upgraded = Database(f"sqlite:///{db_file.as_posix()}")
    try:
        upgraded.create_all()
        upgraded.create_all()  # idempotent
        with upgraded.engine.begin() as conn:
            names = {
                r[0]
                for r in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='trigger'")
                ).fetchall()
            }
            assert {"trg_approvals_immutable_pins", "trg_approvals_immutable_lifecycle",
                    "trg_approvals_no_delete"} <= names
            assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
            assert conn.execute(text("PRAGMA integrity_check")).fetchall() == [("ok",)]
            with pytest.raises((IntegrityError, OperationalError)):
                conn.execute(text("DELETE FROM approvals WHERE id = :id"), {"id": aid_exec})
            with pytest.raises((IntegrityError, OperationalError)):
                conn.execute(
                    text("UPDATE approvals SET status = 'executing' WHERE id = :id"),
                    {"id": aid_pending},
                )
        with upgraded.session() as s:
            assert audit.verify(s).ok is True
            assert approvals.get(upgraded, aid_pending)["status"] == "pending"  # type: ignore[index]
            assert approvals.get(upgraded, aid_exec)["status"] == "executed"  # type: ignore[index]
    finally:
        upgraded.dispose()


@pytest.mark.anyio
async def test_r4_residual_non_dict_json_errors_and_finite_retry_after(
    tmp_path: Path, db: Database
) -> None:
    settings = settings_for(tmp_path)
    policy = repair_service.WritePolicy(settings, db)
    write_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    read_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")

    writer_responses = [
        httpx.Response(403, json=["You have exceeded a secondary rate limit"]),
        httpx.Response(422, json=123),
    ]
    async with GitHubWriter(
        write_cred, policy, db, transport=httpx.MockTransport(lambda _r: writer_responses.pop(0))
    ) as writer:
        with pytest.raises(RateLimitExhausted):
            await writer._call("POST", "/user/repos", {"name": "x"})  # noqa: SLF001
        with pytest.raises(GitHubError) as exc_422:
            await writer._call("POST", "/user/repos", {"name": "x"})  # noqa: SLF001
        assert exc_422.value.status == 422

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    # Non-dict JSON list errors and bad Retry-After must not AttributeError or spin
    async with GitHubClient(
        read_cred,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(403, json=["You have triggered an abuse detection mechanism"])
        ),
        sleep=fake_sleep,
    ) as c_list_rl:
        with pytest.raises(RateLimitExhausted):
            await c_list_rl.get_json("/repos/o/r")

    async with GitHubClient(
        read_cred,
        transport=httpx.MockTransport(lambda _r: httpx.Response(400, json=["bad payload"])),
        sleep=fake_sleep,
    ) as c_list_400:
        with pytest.raises(GitHubError) as exc_400:
            await c_list_400.get_json("/repos/o/r")
        assert exc_400.value.status == 400 and "bad payload" in str(exc_400.value)

    for bad_retry in ("NaN", "inf", "-inf", "-5", "abc"):
        sleeps.clear()
        async with GitHubClient(
            read_cred,
            transport=httpx.MockTransport(
                lambda _r, ra=bad_retry: httpx.Response(
                    403, headers={"Retry-After": ra}, json={"message": "Wait"}
                )
            ),
            sleep=fake_sleep,
            max_attempts=3,
        ) as c_bad:
            with pytest.raises(RateLimitExhausted):
                await c_bad.get_json("/repos/o/r")
        assert sleeps == [], f"malformed/non-finite Retry-After={bad_retry!r} should fail closed"

    # Valid finite 0s / short Retry-After retries max_attempts - 1 times cleanly then raises
    sleeps.clear()
    async with GitHubClient(
        read_cred,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(403, headers={"Retry-After": "1"}, json={"message": "Wait"})
        ),
        sleep=fake_sleep,
        max_attempts=3,
    ) as c_short:
        with pytest.raises(RateLimitExhausted):
            await c_short.get_json("/repos/o/r")
    assert sleeps == [1.0, 1.0]


@pytest.mark.anyio
async def test_r4_residual_pre_try_exception_after_claim_finalizes_intent_and_approval(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, _full = await _seed_approved_idea(tmp_path, db)
    orig_claim = approvals.claim_atomic

    def claim_then_activate_stop(*args: Any, **kwargs: Any) -> Any:
        res = orig_claim(*args, **kwargs)
        settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
        settings.stop_file.write_text("STOP\n", encoding="utf-8")
        return res

    monkeypatch.setattr(approvals, "claim_atomic", claim_then_activate_stop)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        sv = _FakeServices(settings, db, w, r)
        with pytest.raises(PolicyViolation, match="emergency stop"):
            await h_approval(sv, _claimed_approval_job(ap_id))  # type: ignore[arg-type]

    assert remote.writes() == []
    assert approvals.get(db, ap_id)["status"] == "failed"  # type: ignore[index]
    with db.session() as s:
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_id)).one()
        pi = s.get(ProjectIdea, idea_id)
        assert ir.status == "failed"
        assert pi is not None and pi.status == "proposed"


@pytest.mark.anyio
async def test_r4_residual_reconcile_rejects_unexpected_extra_remote_files(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_idea(tmp_path, db)
    files = render("python-cli", score_idea(IDEA, []).idea)
    file_hashes = {
        f["path"]: str(f["sha256"]) for f in creator_service.file_manifest(files)
    }
    op_id = "op-extra-remote-files"
    assert approvals.claim_atomic(
        db, ap_id, kind="create_repo", repository=full, pin="habit-forge", subject_id=idea_id,
        intent_operation_id=op_id,
        intent_payload={
            "idea_id": idea_id, "name": "habit-forge", "template": "python-cli",
            "manifest_sha256": creator_service.manifest_sha256(files),
            "file_hashes": file_hashes,
        },
    ) is not None

    base_sha = remote.add_repo(full, {"README.md": "# habit-forge\n"})
    tree_sha = f"{base_sha[:8]}_extra_tree"
    remote.repos[full].trees[tree_sha] = {
        **files,
        ".github/workflows/pwn.yml": "on: push\n",
    }
    commit_sha = f"{base_sha[:8]}_extra_commit"
    remote.repos[full].commits[commit_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "chore: starter project scaffolded by NEXUS AI",
    }
    remote.repos[full].refs["main"] = commit_sha

    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, op_id)

    assert rec["status"] == "reconciliation_required"
    assert rec["outcome"] == "unexpected_files_on_repo"
    assert approvals.get(db, ap_id)["status"] == "uncertain"  # type: ignore[index]
    with db.session() as s:
        pi = s.get(ProjectIdea, idea_id)
        assert pi is not None and pi.status == "proposed"


def test_r4_residual_sqlite_whitespace_dates_and_no_unclaimed_approved_to_executed(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "hardened_triggers.db"
    db = Database(f"sqlite:///{db_file.as_posix()}")
    db.create_all()
    try:
        def _req(tag: str) -> int:
            aid, _ = approvals.request(db, ApprovalRequest(
                kind="create_repo", repository=f"{OWNER}/{tag}", pin=tag, subject_id=1,
                title=f"Create {tag}",
            ), "creator")
            return aid

        ap_tab = _req("tab")
        ap_nl = _req("nl")
        ap_empty_dt = _req("emptydt")
        ap_bad_dt = _req("baddt")

        ap_appr = _req("appr-direct")
        approvals.decide(db, ap_appr, "approve", "owner", "approved cleanly")
        with pytest.raises(ApprovalError, match="atomically claimed"):
            approvals.mark_executed(db, ap_appr, {"ok": True})

        ap_appr_fail = _req("appr-fail")
        approvals.decide(db, ap_appr_fail, "approve", "owner", "approved cleanly")

        con = sqlite3.connect(db_file)
        con.execute("PRAGMA foreign_keys = ON")
        try:
            for sql_stmt, params in (
                (
                    "UPDATE approvals SET status='approved', decided_by=?, "
                    "decided_at='2026-12-01 00:00:00' WHERE id=?",
                    ("\t", ap_tab),
                ),
                (
                    "UPDATE approvals SET status='approved', decided_by=?, "
                    "decided_at='2026-12-01 00:00:00' WHERE id=?",
                    ("\n ", ap_nl),
                ),
                (
                    "UPDATE approvals SET status='approved', decided_by='owner', "
                    "decided_at=? WHERE id=?",
                    ("", ap_empty_dt),
                ),
                (
                    "UPDATE approvals SET status='approved', decided_by='owner', "
                    "decided_at=? WHERE id=?",
                    ("not-a-date", ap_bad_dt),
                ),
                (
                    "UPDATE approvals SET status='executed', "
                    "executed_at='2026-12-01 00:00:00' WHERE id=?",
                    (ap_appr,),
                ),
                (
                    "UPDATE approvals SET status='failed', "
                    "executed_at='2026-12-01 00:00:00', error=NULL WHERE id=?",
                    (ap_appr_fail,),
                ),
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    con.execute(sql_stmt, params)
                con.rollback()
        finally:
            con.close()

        assert approvals.get(db, ap_tab)["status"] == "pending"  # type: ignore[index]
        assert approvals.get(db, ap_bad_dt)["status"] == "pending"  # type: ignore[index]
        assert approvals.get(db, ap_appr)["status"] == "approved"  # type: ignore[index]
        # Legitimate policy refusal before claim still marks approved -> failed when error is given
        approvals.mark_executed(db, ap_appr_fail, error="refused by policy")
        assert approvals.get(db, ap_appr_fail)["status"] == "failed"  # type: ignore[index]
    finally:
        db.dispose()
