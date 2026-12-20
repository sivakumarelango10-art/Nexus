"""Round-3 security remediation regression tests for P0/P1 second-audit findings."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.core.policy import AutonomyPolicy
from nexus.db.models import (
    Approval,
    OperationIntent,
    RepairJob,
    Repository,
    RepositoryPolicy,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.db.validators import parse_canonical_timestamp
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient, RateLimitExhausted
from nexus.github.protection import ProtectionError, verify_live_protection
from nexus.repair import service as repair_service
from nexus.repair.edits import digest, render_diff
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_audit_remediation import _enable_branch_push_settings, _seed_proposed_job
from tests.unit.test_repair import BUGGY, FIXED, reader_for, settings_for, writer_for

REPO = f"{OWNER}/app-one"


def _seed_pr_stage(
    tmp_path: Path,
    db: Database,
    remote: FakeRemote,
    suffix: str,
    *,
    base_branch: str = "main",
    mode: int = 3,
) -> tuple[Any, int, int, str, str, str, str]:
    job_id, base = _seed_proposed_job(db, remote, REPO, suffix)
    if base_branch != "main":
        remote.repos[REPO].default = base_branch
        remote.repos[REPO].refs[base_branch] = remote.repos[REPO].refs.pop("main")
        with db.session() as s:
            r = s.query(Repository).filter_by(full_name=REPO).one()
            r.default_branch = base_branch
    settings = _enable_branch_push_settings(tmp_path, db, REPO)
    if mode != 3:
        AutonomyPolicy(settings, db).set_global(
            mode=mode, default_mode=mode, actor="owner", reason="round3 test setup"
        )
    diff_hash = digest(render_diff({"calc.py": BUGGY}, {"calc.py": FIXED}))
    return settings, job_id, 0, base, base_branch, diff_hash, f"nexus/fix/{suffix}"


async def _push_and_approve_open_pr(
    settings: Any,
    db: Database,
    remote: FakeRemote,
    job_id: int,
    base: str,
) -> tuple[int, str, str, str]:
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        pushed = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
    assert pushed.status == "branch_pushed" and pushed.branch and pushed.head_sha
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        assert jr is not None and jr.diff_hash
        d_hash = jr.diff_hash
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
        risk_tier="low",
        title="Open PR",
    ), "agent")
    approvals.decide(db, ap_id, "approve", "owner", "approved for PR")
    return ap_id, pushed.branch, pushed.head_sha, d_hash


# ------------------------------------------------------------------ P0: Approval finalization
@pytest.mark.anyio
async def test_p0_open_and_merge_single_tx_and_crash_boundaries(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, job_id, _, base, _, _, _ = _seed_pr_stage(tmp_path, db, remote, "p0_tx", mode=5)
    ap_pr, branch, head_sha, d_hash = await _push_and_approve_open_pr(
        settings, db, remote, job_id, base
    )

    # 1. Crash BEFORE final commit completes (inside mark_executed_in_session): rolls back cleanly
    # to uncertain, and reconciliation recovers remote PR #1 without creating PR #2.
    def boom_in_tx(*_a: Any, **_k: Any) -> None:
        raise asyncio.CancelledError("crash inside final PR transaction before commit")

    monkeypatch.setattr(approvals, "mark_executed_in_session", boom_in_tx)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(asyncio.CancelledError):
            await repair_service.open_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=ap_pr
            )
    monkeypatch.undo()

    assert len(remote.repos[REPO].pulls) == 1
    with db.session() as s:
        pr_intent = s.query(OperationIntent).filter_by(job_id=job_id, kind="open_pr").one()
        assert pr_intent.status == "uncertain"
        pr_op_id = pr_intent.operation_id
    assert approvals.get(db, ap_pr)["status"] == "uncertain"  # type: ignore[index]

    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, pr_op_id)
    assert rec["status"] == "succeeded" and rec["pr"] == 1
    assert approvals.get(db, ap_pr)["status"] == "executed"  # type: ignore[index]
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        assert jr is not None and jr.status == "pr_opened" and jr.pr_number == 1

    # 2. Crash AFTER post-PR/post-merge DB commit (inside announce): state already atomic!
    ap_m, _ = approvals.request(db, ApprovalRequest(
        kind="merge",
        repository=REPO,
        pin=head_sha,
        subject_id=job_id,
        branch=branch,
        commit_sha=head_sha,
        parent_sha=base,
        base_sha=base,
        diff_hash=d_hash,
        risk_tier="low",
        title="Merge PR",
    ), "agent")
    approvals.decide(db, ap_m, "approve", "owner", "approved merge")

    # First test crash right before final merge commit completes
    def boom_merge_tx(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("db error right before merge commit")

    monkeypatch.setattr(approvals, "mark_executed_in_session", boom_merge_tx)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        oc_unc = await repair_service.merge_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=ap_m
        )
    monkeypatch.undo()
    assert oc_unc.status == "uncertain" and oc_unc.operation_id
    assert approvals.get(db, ap_m)["status"] == "uncertain"  # type: ignore[index]

    async with reader_for(remote) as r:
        rec_m = await repair_service.reconcile_operation_intent(db, r, oc_unc.operation_id)
    assert rec_m["status"] == "succeeded" and rec_m["merge_sha"]
    assert approvals.get(db, ap_m)["status"] == "executed"  # type: ignore[index]
    with db.session() as s:
        jr_m = s.get(RepairJob, job_id)
        assert jr_m is not None and jr_m.status == "merged"
        f_row = s.get(ScanFinding, jr_m.finding_id)
        assert f_row is not None and f_row.status == "fixed"


@pytest.mark.anyio
async def test_p0_post_commit_crash_already_atomic_and_reconcile_repairs_unfinished(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, job_id, _, base, _, _, _ = _seed_pr_stage(tmp_path, db, remote, "p0_after")
    ap_pr, branch, head_sha, d_hash = await _push_and_approve_open_pr(
        settings, db, remote, job_id, base
    )

    def boom_after_commit(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("announce failed after atomic commit")

    monkeypatch.setattr(repair_service, "announce", boom_after_commit)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(RuntimeError, match="announce failed"):
            await repair_service.open_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=ap_pr
            )
    monkeypatch.undo()
    assert approvals.get(db, ap_pr)["status"] == "executed"  # type: ignore[index]
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        assert jr is not None and jr.status == "pr_opened"

    # Simulate legacy split-tx database inconsistency: intent is succeeded or failed while its
    # linked Approval stayed in 'executing' (e.g. from pre-Round-3 partial commit crash).
    job2, base2 = _seed_proposed_job(db, remote, REPO, "p0_legacy_succ")
    job3, base3 = _seed_proposed_job(db, remote, REPO, "p0_legacy_fail")
    ap2, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="s" * 40, subject_id=job2,
        branch="nexus/fix/l2", commit_sha="s" * 40, parent_sha=base2,
        base_sha=base2, diff_hash=d_hash, risk_tier="low", title="Legacy Succeeded",
    ), "agent")
    approvals.decide(db, ap2, "approve", "owner", "approved")
    approvals.claim_atomic(
        db, ap2, kind="open_pr", repository=REPO, pin="s" * 40, subject_id=job2,
        branch="nexus/fix/l2", commit_sha="s" * 40, parent_sha=base2,
        base_sha=base2, diff_hash=d_hash, intent_operation_id="op-legacy-succ",
        intent_job_id=job2,
    )
    ap3, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="f" * 40, subject_id=job3,
        branch="nexus/fix/l3", commit_sha="f" * 40, parent_sha=base3,
        base_sha=base3, diff_hash=d_hash, risk_tier="low", title="Legacy Failed",
    ), "agent")
    approvals.decide(db, ap3, "approve", "owner", "approved")
    approvals.claim_atomic(
        db, ap3, kind="open_pr", repository=REPO, pin="f" * 40, subject_id=job3,
        branch="nexus/fix/l3", commit_sha="f" * 40, parent_sha=base3,
        base_sha=base3, diff_hash=d_hash, intent_operation_id="op-legacy-fail",
        intent_job_id=job3,
    )
    with db.session() as s:
        i2 = s.query(OperationIntent).filter_by(operation_id="op-legacy-succ").one()
        i2.status = "succeeded"
        i2.result = {"number": 404, "html_url": f"https://github.com/{REPO}/pull/404"}
        i3 = s.query(OperationIntent).filter_by(operation_id="op-legacy-fail").one()
        i3.status = "failed"
        i3.error = "legacy failed before mark_executed"
        j3_row = s.get(RepairJob, job3)
        assert j3_row is not None
        j3_row.status = "uncertain"
        j3_row.branch = "nexus/fix/l3"
        j3_row.head_sha = "f" * 40

    async with reader_for(remote) as r:
        r2 = await repair_service.reconcile_operation_intent(db, r, "op-legacy-succ")
        r3 = await repair_service.reconcile_operation_intent(db, r, "op-legacy-fail")
    assert r2["changed"] is True and r2["outcome"] == "finalized_unfinished_approval"
    assert approvals.get(db, ap2)["status"] == "executed"  # type: ignore[index]
    with db.session() as s:
        j2_row = s.get(RepairJob, job2)
        assert j2_row is not None and j2_row.status == "pr_opened" and j2_row.pr_number == 404

    assert r3["changed"] is True and r3["outcome"] == "finalized_unfinished_approval"
    assert approvals.get(db, ap3)["status"] == "failed"  # type: ignore[index]
    with db.session() as s:
        j3_row = s.get(RepairJob, job3)
        assert j3_row is not None and j3_row.status == "branch_pushed"


# ------------------------------------------------------------------ P0: PR reconciliation
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scenario", "expected_intent", "expected_outcome", "expected_ap", "expected_job"),
    [
        ("missing", "failed", "pr_absent", "failed", "branch_pushed"),
        ("open", "succeeded", "open", "executed", "pr_opened"),
        ("closed_unmerged", "failed", "pr_closed_unmerged", "failed", "branch_pushed"),
        ("closed_merged", "succeeded", "closed_merged", "executed", "merged"),
        ("wrong_base", "reconciliation_required", "wrong_base_branch", "uncertain", "uncertain"),
        (
            "ambiguous_multi",
            "reconciliation_required",
            "ambiguous_pull_requests",
            "uncertain",
            "uncertain",
        ),
        (
            "head_sha_mismatch",
            "reconciliation_required",
            "head_sha_mismatch",
            "uncertain",
            "uncertain",
        ),
    ],
)
async def test_p0_pr_reconciliation_distinguishes_all_states(
    tmp_path: Path,
    db: Database,
    scenario: str,
    expected_intent: str,
    expected_outcome: str,
    expected_ap: str,
    expected_job: str,
) -> None:
    remote = FakeRemote()
    settings, job_id, _, base, _, d_hash, _ = _seed_pr_stage(
        tmp_path, db, remote, f"pr_{scenario}", base_branch="trunk"
    )
    ap_id, branch, head_sha, _ = await _push_and_approve_open_pr(
        settings, db, remote, job_id, base
    )
    op_id = f"op-{scenario}"
    claimed = approvals.claim_atomic(
        db, ap_id, kind="open_pr", repository=REPO, pin=head_sha, subject_id=job_id,
        branch=branch, commit_sha=head_sha, parent_sha=base, base_sha=base,
        diff_hash=d_hash, intent_operation_id=op_id, intent_job_id=job_id,
        intent_payload={"base": "trunk"},
    )
    assert claimed is not None
    repair_service._record_uncertain_intent(  # noqa: SLF001
        db, op_id, job_id=job_id, approval_id=ap_id, full_name=REPO, error="simulated timeout"
    )

    repo = remote.repos[REPO]
    if scenario == "open":
        repo.pulls[1] = {
            "head": branch, "base": "trunk", "state": "open", "draft": False, "merged": False
        }
    elif scenario == "closed_unmerged":
        # Omit "merged" in list payload (real GitHub REST omits it) -> forces detail GET /pulls/1
        repo.pulls[1] = {
            "head": branch, "base": "trunk", "state": "closed", "draft": False, "merged": False
        }
    elif scenario == "closed_merged":
        repo.pulls[1] = {
            "head": branch, "base": "trunk", "state": "closed", "draft": False, "merged": True
        }
    elif scenario == "wrong_base":
        repo.refs["develop"] = base
        repo.pulls[1] = {
            "head": branch, "base": "develop", "state": "open", "draft": False, "merged": False
        }
    elif scenario == "ambiguous_multi":
        repo.pulls[1] = {
            "head": branch, "base": "trunk", "state": "closed", "draft": False, "merged": False
        }
        repo.pulls[2] = {
            "head": branch, "base": "trunk", "state": "open", "draft": False, "merged": False
        }
    elif scenario == "head_sha_mismatch":
        repo.pulls[1] = {
            "head": branch, "base": "trunk", "state": "open", "draft": False, "merged": False
        }
        repo.refs[branch] = "other_sha_" + "0" * 30

    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, op_id)

    assert rec["status"] == expected_intent
    assert rec["outcome"] == expected_outcome
    ap_row = approvals.get(db, ap_id)
    assert ap_row is not None and ap_row["status"] == expected_ap
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        assert jr is not None and jr.status == expected_job
        if scenario == "closed_merged":
            assert jr.merge_sha is not None and jr.status != "pr_opened"
            f_row = s.get(ScanFinding, jr.finding_id)
            assert f_row is not None and f_row.status == "fixed"
        elif scenario == "closed_unmerged":
            assert jr.pr_number is None


# ------------------------------------------------------------------ P0: GitHub rate-limit handling
@pytest.mark.anyio
async def test_p0_rate_limit_detection_retries_and_never_waives_private_repo(
    tmp_path: Path, db: Database
) -> None:
    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    priv_repo = f"{OWNER}/priv-rl"
    settings = settings_for(
        tmp_path,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=priv_repo,
    )
    AutonomyPolicy(settings, db).set_repository(
        priv_repo, "owner", "waive private repo tier",
        fields={"allow_unprotected_default_branch": True},
    )

    def mk_transport(
        prot_responses: list[httpx.Response], *, ruleset_resp: httpx.Response | None = None
    ) -> httpx.MockTransport:
        idx = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal idx
            p = req.url.path
            if p == f"/repos/{priv_repo}":
                return httpx.Response(200, json={
                    "full_name": priv_repo, "private": True, "default_branch": "main",
                    "fork": False, "archived": False, "disabled": False,
                    "permissions": {"push": True},
                })
            if p == f"/repos/{priv_repo}/branches/main":
                return httpx.Response(200, json={"name": "main", "commit": {"sha": "a" * 40}})
            if p.endswith("/protection"):
                resp = prot_responses[min(idx, len(prot_responses) - 1)]
                idx += 1
                return resp
            if "/rules/branches/" in p:
                return httpx.Response(200, json=[])
            if p.endswith("/rulesets"):
                return ruleset_resp or httpx.Response(
                    403, json={"message": "Upgrade to GitHub Pro"}
                )
            return httpx.Response(404, json={"message": "Not Found"})

        return httpx.MockTransport(handler)

    cases: list[tuple[str, list[httpx.Response]]] = [
        (
            "403_body_secondary_no_headers",
            [httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "100"},
                json={"message": "You have exceeded a secondary rate limit. Please wait."},
            )],
        ),
        (
            "403_abuse_detection_body",
            [httpx.Response(
                403,
                json={"message": "You have triggered an abuse detection mechanism."},
            )],
        ),
        (
            "403_short_retry_after_exhausted",
            [httpx.Response(
                403,
                headers={"retry-after": "1", "x-ratelimit-remaining": "50"},
                json={"message": "Please wait"},
            )] * 3,
        ),
        (
            "429_short_retry_after_exhausted",
            [httpx.Response(429, headers={"retry-after": "1"}, json={"message": "slow"})] * 3,
        ),
        (
            "429_without_headers",
            [httpx.Response(429, json={"message": "limit reached"})],
        ),
        (
            "429_long_retry_after",
            [httpx.Response(429, headers={"retry-after": "120"}, json={"message": "wait"})],
        ),
    ]
    for _label, resps in cases:
        async with GitHubClient(
            cred, transport=mk_transport(resps), sleep=lambda _s: asyncio.sleep(0), max_attempts=3
        ) as cl:
            with pytest.raises(RateLimitExhausted, match="rate limit"):
                await cl.get_json(f"/repos/{priv_repo}/branches/main/protection")
        async with GitHubClient(
            cred, transport=mk_transport(resps), sleep=lambda _s: asyncio.sleep(0), max_attempts=3
        ) as cl:
            with pytest.raises(ProtectionError, match="rate limit"):
                await verify_live_protection(
                    cl, settings, db, priv_repo, "nexus/fix/rl", require_protected_default=True
                )
        # Also verify paginate() and count() propagate RateLimitExhausted cleanly
        async with GitHubClient(
            cred, transport=mk_transport(resps), sleep=lambda _s: asyncio.sleep(0), max_attempts=3
        ) as cl:
            with pytest.raises(RateLimitExhausted):
                await cl.paginate(f"/repos/{priv_repo}/branches/main/protection")
            with pytest.raises(RateLimitExhausted):
                await cl.count(f"/repos/{priv_repo}/branches/main/protection")

    # 403 short retry-after that recovers on attempt 2 must succeed cleanly
    recover_tr = mk_transport([
        httpx.Response(403, headers={"retry-after": "1"}, json={"message": "secondary rate limit"}),
        httpx.Response(200, json={
            "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}
        }),
    ], ruleset_resp=httpx.Response(200, json=[]))
    async with GitHubClient(
        cred, transport=recover_tr, sleep=lambda _s: asyncio.sleep(0), max_attempts=3
    ) as cl:
        rep_ok = await verify_live_protection(cl, settings, db, priv_repo, "nexus/fix/ok")
        assert rep_ok.verified is True and rep_ok.status == "protected"

    # Genuine GitHub plan 403 still honors explicit private waiver
    plan_tr = mk_transport(
        [httpx.Response(403, json={"message": "Upgrade to GitHub Pro"})],
        ruleset_resp=httpx.Response(403, json={"message": "Upgrade to GitHub Pro"}),
    )
    async with GitHubClient(cred, transport=plan_tr, sleep=lambda _s: asyncio.sleep(0)) as cl:
        rep_waived = await verify_live_protection(cl, settings, db, priv_repo, "nexus/fix/w")
        assert rep_waived.verified is True and rep_waived.status == "waived_unprotected_private"


@pytest.mark.anyio
async def test_p0_open_and_merge_rate_limit_requeues_atomically_then_succeeds(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, job_id, _, base, _, _, _ = _seed_pr_stage(tmp_path, db, remote, "rl_flow", mode=5)
    ap_pr, branch, head_sha, d_hash = await _push_and_approve_open_pr(
        settings, db, remote, job_id, base
    )

    remote.inject.append((
        "POST",
        r"/pulls$",
        httpx.Response(403, json={"message": "You have exceeded a secondary rate limit"}),
    ))
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(RateLimitExhausted):
            await repair_service.open_approved_pr(
                settings, db, job_id, writer=w, reader=r, approval_id=ap_pr
            )
    assert approvals.get(db, ap_pr)["status"] == "approved"  # type: ignore[index]
    with db.session() as s:
        failed_ir = s.query(OperationIntent).filter_by(approval_id=ap_pr).one()
        assert failed_ir.status == "failed"
        assert str(failed_ir.error or "").startswith("rate_limited:")

    # Retrying with same approval succeeds cleanly
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        opened = await repair_service.open_approved_pr(
            settings, db, job_id, writer=w, reader=r, approval_id=ap_pr
        )
    assert opened.status == "pr_opened"
    assert approvals.get(db, ap_pr)["status"] == "executed"  # type: ignore[index]


# ------------------------------------------------------------------ P1: SQLite trigger hardening
def test_p1_sqlite_triggers_close_claimed_at_null_and_expiry_escape_hatches(
    db: Database,
) -> None:
    # 1. Cannot extend expires_at in pending, approved, or executing (incl. tz/format/invalid)
    aid_p, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="p" * 40, subject_id=101,
        branch="nexus/fix/p1a", commit_sha="p" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, title="Pending Expiry Guard",
    ), "agent")
    stored_exp = approvals.get(db, aid_p)
    assert stored_exp is not None
    orig_exp = parse_canonical_timestamp(stored_exp["expires_at"])
    assert orig_exp is not None
    # Relative +1h extensions formatted as canonical Z and negative offset (-12:00 pushes local
    # hour/date earlier while advancing the actual UTC instant past orig_exp, any day of year).
    ext_utc_z = (orig_exp + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ext_tz_neg12 = (
        (orig_exp + timedelta(hours=1))
        .astimezone(timezone(timedelta(hours=-12)))
        .isoformat(timespec="seconds")
    )
    bad_expiries = (
        "2099-01-01 00:00:00",
        ext_utc_z,
        ext_tz_neg12,
        "never",
        "now",
    )
    for bad_exp in bad_expiries:
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text("UPDATE approvals SET expires_at = :exp WHERE id = :id"),
                {"exp": bad_exp, "id": aid_p},
            )

    approvals.decide(db, aid_p, "approve", "owner", "approved")
    for bad_exp in bad_expiries:
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text("UPDATE approvals SET expires_at = :exp WHERE id = :id"),
                {"exp": bad_exp, "id": aid_p},
            )

    # 2. Direct SQL cannot reset executing -> approved with claimed_at = NULL when no failed
    # rate-limit OperationIntent exists (no-intent, executing, succeeded, uncertain, non-rl fail)
    claimed = approvals.claim_atomic(
        db, aid_p, kind="open_pr", repository=REPO, pin="p" * 40, subject_id=101,
        branch="nexus/fix/p1a", commit_sha="p" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, intent_operation_id="op-trig-1",
    )
    assert claimed is not None

    for bad_exp in bad_expiries:
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text("UPDATE approvals SET expires_at = :exp WHERE id = :id"),
                {"exp": bad_exp, "id": aid_p},
            )

    # Cannot clear claimed_at while staying executing
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET claimed_at = NULL WHERE id = :id"),
            {"id": aid_p},
        )

    # While OperationIntent is 'executing', SQL reset executing -> approved + claimed_at=NULL aborts
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET status = 'approved', claimed_at = NULL WHERE id = :id"),
            {"id": aid_p},
        )

    # Even if intent is failed WITHOUT 'rate_limited:' marker, SQL reset still aborts
    with db.session() as s:
        ir = s.query(OperationIntent).filter_by(operation_id="op-trig-1").one()
        ir.status = "failed"
        ir.error = "http 422 validation error"
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET status = 'approved', claimed_at = NULL WHERE id = :id"),
            {"id": aid_p},
        )

    # If intent is 'succeeded' or 'uncertain', SQL reset still aborts
    for bad_state in ("succeeded", "uncertain", "reconciliation_required"):
        with db.session() as s:
            ir = s.query(OperationIntent).filter_by(operation_id="op-trig-1").one()
            ir.status = bad_state
            ir.error = "rate_limited: fake"
        with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
            s.execute(
                text("UPDATE approvals SET status = 'approved', claimed_at = NULL WHERE id = :id"),
                {"id": aid_p},
            )
        with pytest.raises(ApprovalError):
            approvals.requeue_rate_limited(db, aid_p, "429")

    # Reset without any OperationIntent row (approval aid_no_intent) also aborts in SQL & Python
    aid_no_int, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="n" * 40, subject_id=102,
        branch="nexus/fix/noint", commit_sha="n" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, title="No Intent",
    ), "agent")
    approvals.decide(db, aid_no_int, "approve", "owner", "approved")
    approvals.claim_atomic(
        db, aid_no_int, kind="open_pr", repository=REPO, pin="n" * 40, subject_id=102,
        branch="nexus/fix/noint", commit_sha="n" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64,
    )
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET status = 'approved', claimed_at = NULL WHERE id = :id"),
            {"id": aid_no_int},
        )
    with pytest.raises(ApprovalError, match="no tracked OperationIntent"):
        approvals.requeue_rate_limited(db, aid_no_int, "429")

    # Reset when expired also aborts in SQL
    aid_exp, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository=REPO, pin="x" * 40, subject_id=103,
        branch="nexus/fix/exp", commit_sha="x" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, title="Expired",
    ), "agent")
    approvals.decide(db, aid_exp, "approve", "owner", "approved")
    approvals.claim_atomic(
        db, aid_exp, kind="open_pr", repository=REPO, pin="x" * 40, subject_id=103,
        branch="nexus/fix/exp", commit_sha="x" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, intent_operation_id="op-trig-exp",
    )
    with db.session() as s:
        ir_e = s.query(OperationIntent).filter_by(operation_id="op-trig-exp").one()
        ir_e.status = "failed"
        ir_e.error = "rate_limited: 429"
        row_e = s.get(Approval, aid_exp)
        assert row_e is not None
        row_e.expires_at = datetime.now(UTC) - timedelta(seconds=10)  # shortening is valid
    with pytest.raises((IntegrityError, OperationalError)), db.session() as s:
        s.execute(
            text("UPDATE approvals SET status = 'approved', claimed_at = NULL WHERE id = :id"),
            {"id": aid_exp},
        )

    # Legitimate rate-limit requeue with matching failed rate_limited intent works and can re-claim
    with db.session() as s:
        ir_ok = s.query(OperationIntent).filter_by(operation_id="op-trig-1").one()
        ir_ok.status = "executing"
        ir_ok.error = None
    approvals.requeue_rate_limited(
        db, aid_p, "GitHub 429", kind="open_pr", repository=REPO, pin="p" * 40,
        subject_id=101, branch="nexus/fix/p1a", commit_sha="p" * 40, parent_sha="b" * 40,
        base_sha="b" * 40, diff_hash="d" * 64, operation_id="op-trig-1",
    )
    assert approvals.get(db, aid_p)["status"] == "approved"  # type: ignore[index]


def test_p1_migration_upgrades_legacy_triggers_idempotently(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_upgrade.db"
    old_trig = (
        "CREATE TRIGGER trg_approvals_immutable_lifecycle "
        "BEFORE UPDATE ON approvals "
        "WHEN (OLD.status != 'pending' AND NEW.expires_at > OLD.expires_at) "
        "BEGIN SELECT RAISE(ABORT, 'old'); END"
    )
    con = sqlite3.connect(db_file)
    con.executescript("""
        CREATE TABLE repositories (
            id INTEGER PRIMARY KEY, full_name VARCHAR(255) UNIQUE NOT NULL,
            name VARCHAR(255) NOT NULL, owner VARCHAR(255) NOT NULL,
            html_url VARCHAR(512) NOT NULL, topics TEXT NOT NULL,
            visibility VARCHAR(16) NOT NULL, is_private BOOLEAN NOT NULL,
            is_fork BOOLEAN NOT NULL, is_archived BOOLEAN NOT NULL,
            is_disabled BOOLEAN NOT NULL, is_template BOOLEAN NOT NULL,
            size_kb INTEGER NOT NULL, stargazers INTEGER NOT NULL,
            raw_open_issues_count INTEGER NOT NULL,
            category VARCHAR(32) NOT NULL, category_confidence FLOAT NOT NULL,
            category_reasons TEXT NOT NULL, operational_class VARCHAR(32) NOT NULL,
            operational_reasons TEXT NOT NULL, access_status VARCHAR(16) NOT NULL,
            enrichment_status VARCHAR(16) NOT NULL,
            first_seen_at DATETIME NOT NULL, last_seen_at DATETIME NOT NULL
        );
        CREATE TABLE repair_jobs (
            id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL REFERENCES repositories(id),
            finding_id INTEGER, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
            status VARCHAR(32) NOT NULL, risk_reasons TEXT NOT NULL,
            verification TEXT NOT NULL, attempts INTEGER NOT NULL, gate TEXT NOT NULL
        );
        CREATE TABLE repository_policies (
            full_name VARCHAR(255) PRIMARY KEY, mode INTEGER, operations TEXT NOT NULL,
            updated_at DATETIME NOT NULL, updated_by VARCHAR(32) NOT NULL
        );
        CREATE TABLE approvals (
            id INTEGER PRIMARY KEY, created_at DATETIME NOT NULL, kind VARCHAR(16) NOT NULL,
            repository VARCHAR(255) NOT NULL, subject_id INTEGER, subject_key VARCHAR(64),
            pin VARCHAR(128) NOT NULL, branch VARCHAR(128), commit_sha VARCHAR(64),
            parent_sha VARCHAR(64), base_sha VARCHAR(64), diff_hash VARCHAR(64),
            risk_tier VARCHAR(16), title VARCHAR(200) NOT NULL, details TEXT NOT NULL,
            status VARCHAR(16) NOT NULL, requested_by VARCHAR(32) NOT NULL,
            expires_at DATETIME NOT NULL, decided_by VARCHAR(32), decided_at DATETIME,
            reason VARCHAR(500), claimed_at DATETIME, executed_at DATETIME,
            result TEXT NOT NULL, error TEXT
        );
        INSERT INTO repositories VALUES (
            1, 'owner/r', 'r', 'owner', 'https://g/owner/r', '[]', 'private',
            1, 0, 0, 0, 0, 10, 0, 0, 'unknown', 0.0, '[]', 'read_only', '[]',
            'accessible', 'pending', '2026-01-01 00:00:00', '2026-01-01 00:00:00'
        );
        INSERT INTO repair_jobs VALUES (
            1, 1, NULL, '2026-01-01 00:00:00', '2026-01-01 00:00:00',
            'proposed', '[]', '{}', 0, '{}'
        );
        INSERT INTO approvals VALUES (
            1, '2026-01-01 00:00:00', 'open_pr', 'owner/r', 1, NULL, 'p',
            NULL, NULL, NULL, NULL, NULL, 'low', 't', '{}', 'pending',
            'agent', '2099-01-01 00:00:00', NULL, NULL, NULL, NULL, NULL, '{}', NULL
        );
    """)
    con.execute(old_trig)
    con.commit()
    con.close()

    migrated = Database(f"sqlite:///{db_file.as_posix()}")
    migrated.create_all()
    migrated.create_all()  # idempotent on second run

    with migrated.engine.begin() as conn:
        trig_sql = conn.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='trg_approvals_immutable_lifecycle'"
            )
        ).scalar()
        assert trig_sql is not None and "rate_limited:%" in str(trig_sql)
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        assert conn.execute(text("PRAGMA integrity_check")).fetchall() == [("ok",)]
        # Hardened trigger blocks extending pending expiry on migrated row #1
        with pytest.raises((IntegrityError, OperationalError)):
            conn.execute(
                text("UPDATE approvals SET expires_at = '2100-01-01 00:00:00' WHERE id = 1")
            )
        _ = RepositoryPolicy, json
    migrated.dispose()
