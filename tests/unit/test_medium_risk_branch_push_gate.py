"""Regression tests for M1 / Section B: medium-risk branch_push approval gate & tsconfig.vitest."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalRequest
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, PolicyViolation, WritePolicy
from nexus.core.policy.risk import FileChange, classify_changes
from nexus.db.models import (
    Approval,
    OperationIntent,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.orchestrator.queue import ClaimedJob
from nexus.orchestrator.worker import Services, h_approval
from nexus.repair import service as repair_service
from nexus.repair.edits import digest, render_diff
from nexus.repair.generator import FindingContext, build_prompt
from nexus.repair.verification import (
    build_verification_evidence,
    validate_verification_evidence,
)
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import reader_for, settings_for, writer_for

REPO = f"{OWNER}/storeside"
ESLINT_OLD = (
    "export default [\n"
    "  {\n"
    "    languageOptions: {\n"
    "      parserOptions: {\n"
    "        project: 'tsconfig.json',\n"
    "      },\n"
    "    },\n"
    "  },\n"
    "];\n"
)
ESLINT_NEW = ESLINT_OLD.replace(
    "project: 'tsconfig.json'",
    "project: ['tsconfig.json', 'tsconfig.vitest.json']",
)


def _seed_eslint_job(
    db: Database,
    base_sha: str,
    *,
    full_name: str = REPO,
    rel_path: str = "apps/api/eslint.config.mjs",
    new_content: str = ESLINT_NEW,
    risk_tier: str | None = None,
    files_count: int = 1,
    lines_count: int = 2,
    category: str = "lint",
) -> tuple[int, int, str]:
    diff = render_diff({rel_path: ESLINT_OLD}, {rel_path: new_content})
    diff_hash = digest(diff)
    computed = classify_changes([FileChange(path=rel_path, added=1, removed=1)])
    eff_tier = risk_tier or computed.tier
    profile: dict[str, Any] = {
        "node": [
            {
                "path": "apps/api",
                "package_manager": "pnpm",
                "has_lockfile": True,
                "has_eslint": True,
                "has_typescript": False,
                "scripts": {"lint": "eslint"},
            }
        ],
        "python": [],
        "java": False,
        "docs_only": False,
    }
    now_iso = datetime.now(UTC).isoformat()
    passed, evidence, reasons = build_verification_evidence(
        profile=profile,
        steps=[
            {
                "name": "eslint:apps/api",
                "exit_code": 0,
                "timed_out": False,
                "duration_s": 1.2,
                "network": False,
                "analysis": True,
                "tool": "eslint",
                "tool_version": "9.39.5",
                "output_valid": True,
                "started_at": now_iso,
                "completed_at": now_iso,
            }
        ],
        base_sha=base_sha,
        diff_hash=diff_hash,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta={
            "tool": "nexus-secrets",
            "tool_version": "builtin",
            "exit_code": 0,
            "timed_out": False,
            "output_valid": True,
            "started_at": now_iso,
            "completed_at": now_iso,
            "duration_s": 0.1,
            "image": "host-read-only",
            "output_summary": "secret scan findings=0",
        },
        changed_paths=[rel_path],
    )
    assert passed is True, f"seeded evidence failed: {reasons}"
    ok, ev_reasons = validate_verification_evidence(
        evidence, expected_base_sha=base_sha, expected_diff_hash=diff_hash
    )
    assert ok is True, f"seeded evidence invalid: {ev_reasons}"

    with db.session() as s:
        repo = Repository(
            id=1480350849,
            full_name=full_name,
            name=full_name.split("/")[1],
            owner=OWNER,
            html_url=f"https://github.com/{full_name}",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            is_disabled=False,
            default_branch="main",
            last_commit_sha=base_sha,
            default_branch_protected=True,
            can_push=True,
            access_status="accessible",
        )
        s.add(repo)
        s.flush()
        scan = RepositoryScan(
            repository_id=repo.id,
            status="succeeded",
            head_sha=base_sha,
            deep=True,
            profile=profile,
            steps=[],
            summary={"coverage": 1.0},
            health_score=98,
        )
        s.add(scan)
        s.flush()
        finding = ScanFinding(
            scan_id=scan.id,
            repository_id=repo.id,
            fingerprint="abcdef0123456789abcdef0123456789",
            tool="eslint",
            rule="outside-tsconfig",
            severity="low",
            confidence="probable",
            category=category,
            status="open",
            path="apps/api/vitest.config.ts",
            message="not found in tsconfig.json",
            first_seen_at=datetime.now(UTC),
        )
        s.add(finding)
        s.flush()
        job = RepairJob(
            repository_id=repo.id,
            finding_id=finding.id,
            status="proposed",
            base_sha=base_sha,
            risk_tier=eff_tier,
            risk_reasons=computed.reasons,
            explanation="Include tsconfig.vitest.json in eslint parserOptions.project",
            diff=diff,
            diff_hash=diff_hash,
            patch={rel_path: new_content},
            change_stats={"files": files_count, "lines": lines_count},
            verification=evidence,
            provider="fake",
            model="fake-1",
            attempts=1,
        )
        s.add(job)
        s.flush()
        audit.append(
            s,
            "repair",
            "contribution.verified",
            full_name,
            {"job_id": job.id, "diff_hash": diff_hash},
        )
        return job.id, finding.id, diff_hash


def _enable_mode3(tmp_path: Path, db: Database, *, max_risk: str = "low") -> Settings:
    settings = settings_for(
        tmp_path,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=REPO,
        NEXUS_WRITE_ALLOWLIST="",
    )
    AutonomyPolicy(settings, db).set_repository(
        REPO,
        "owner",
        "enable mode 3 assist for storeside",
        fields={"mode": 3, "max_risk": max_risk},
    )
    return settings


def test_decide_branch_push_enforces_max_risk_and_limits(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    aut = AutonomyPolicy(settings, db)

    assert (
        aut.decide_branch_push(REPO, category="lint", risk_tier="low", files=1, lines=2).permission
        == "allow"
    )
    med = aut.decide_branch_push(REPO, category="lint", risk_tier="medium", files=1, lines=2)
    assert med.permission == "approval"
    assert any("above the automatic limit (low)" in r for r in med.reasons)

    high = aut.decide_branch_push(REPO, category="lint", risk_tier="high", files=1, lines=2)
    assert high.permission == "approval"

    crit = aut.decide_branch_push(REPO, category="lint", risk_tier="critical", files=1, lines=2)
    assert crit.permission == "deny"

    oversize = aut.decide_branch_push(REPO, category="lint", risk_tier="low", files=4, lines=2)
    assert oversize.permission == "approval"

    low_improvement = aut.decide_branch_push(
        REPO, category="tests", risk_tier="low", files=1, lines=2
    )
    assert low_improvement.permission == "allow"

    oversize_lines = aut.decide_branch_push(
        REPO, category="lint", risk_tier="low", files=1, lines=61
    )
    assert oversize_lines.permission == "approval"


@pytest.mark.anyio
async def test_route_proposal_requests_branch_push_approval_for_medium_risk(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    job_id, finding_id, diff_hash = _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")

    ctx = repair_service.context_from_dict(
        {
            "full_name": REPO,
            "repo_id": 1480350849,
            "default_branch": "main",
            "private": True,
            "size_kb": 100,
            "finding": {
                "tool": "eslint",
                "rule": "outside-tsconfig",
                "severity": "low",
                "message": "not found in tsconfig.json",
                "path": "apps/api/vitest.config.ts",
                "line": None,
            },
            "fingerprint": "abcdef0123456789abcdef0123456789",
            "scan_head": base,
            "baseline": [],
            "baseline_coverage": 1.0,
            "related": [],
            "category": "lint",
            "job_kind": "defect",
            "allowed_paths": [],
        }
    )
    risk = classify_changes([FileChange(path="apps/api/eslint.config.mjs", added=1, removed=1)])
    assert risk.tier == "medium"
    outcome = repair_service.RepairOutcome(job_id, "proposed", risk.tier)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.route_proposal(
            settings,
            db,
            ctx,
            finding_id,
            job_id,
            outcome,
            risk=risk,
            files=1,
            lines=2,
            writer=w,
            reader=r,
        )

    assert out.status == "awaiting_approval"
    assert out.branch is not None and out.branch.startswith("nexus/fix/")
    # Zero remote branches created before human approval.
    assert set(remote.repos[REPO].refs) == {"main"}
    pending = approvals.list_approvals(db, "pending")
    assert len(pending) == 1
    ap = pending[0]
    assert ap["kind"] == "branch_push"
    assert ap["pin"] == diff_hash
    assert ap["branch"] == out.branch
    assert ap["commit_sha"] is None
    assert ap["base_sha"] == base
    assert ap["parent_sha"] == base
    assert ap["diff_hash"] == diff_hash
    assert ap["risk_tier"] == "medium"
    assert ap["subject_id"] == job_id


@pytest.mark.anyio
async def test_medium_risk_push_requires_one_time_approval_and_executes_via_worker(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    job_id, _, diff_hash = _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = repair_service._deterministic_branch(  # type: ignore[attr-defined]
        "fix", "outside-tsconfig", "abcdef0123456789abcdef0123456789", job_id
    )

    # 1. Direct push_feature_branch without approval fails closed with zero remote writes.
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="one-time human approval"):
            await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
    assert set(remote.repos[REPO].refs) == {"main"}

    # 2. Direct GitHubWriter.commit_files also refuses unapproved medium-risk path.
    remote.repos[REPO].refs["nexus/fix/bypass"] = base
    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="exceeds automatic limits"):
            await w.commit_files(
                REPO,
                "nexus/fix/bypass",
                "main",
                base,
                {"apps/api/eslint.config.mjs": ESLINT_NEW},
                "bypass",
            )
    assert set(remote.repos[REPO].refs) == {"main", "nexus/fix/bypass"}
    del remote.repos[REPO].refs["nexus/fix/bypass"]

    # 3. Request approval and approve once; execute through worker.h_approval.
    with db.session() as s:
        jr = s.get(RepairJob, job_id)
        assert jr is not None
        jr.status = "awaiting_approval"
        jr.branch = branch
    ap_id, created = approvals.request(
        db,
        ApprovalRequest(
            kind="branch_push",
            repository=REPO,
            pin=diff_hash,
            subject_id=job_id,
            branch=branch,
            commit_sha=None,
            parent_sha=base,
            base_sha=base,
            diff_hash=diff_hash,
            risk_tier="medium",
            title="Push medium-risk eslint config fix",
        ),
        "repair",
    )
    assert created is True
    approvals.decide(db, ap_id, "approve", "owner", "Reviewed 1-line tsconfig.vitest.json fix")

    class _FakeServices(Services):
        def __init__(self) -> None:
            self.settings = settings
            self.db = db

        async def writer(self):  # type: ignore[override]
            return writer_for(remote, settings, db)

        async def reader(self):  # type: ignore[override]
            return reader_for(remote)

    sv = _FakeServices()
    out = await h_approval(
        sv,
        ClaimedJob(
            id=1,
            kind="approval",
            target=f"approval#{ap_id}",
            params={"approval_id": ap_id},
            attempts=1,
            checkpoint={},
        ),
    )
    assert out["ok"] is True
    assert out["kind"] == "branch_push"
    assert out["status"] == "branch_pushed"
    assert branch in remote.repos[REPO].refs
    assert remote.repos[REPO].pulls == {}

    ap_after = approvals.get(db, ap_id)
    assert ap_after is not None and ap_after["status"] == "executed"
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.approval_id == ap_id)
        ).one()
        assert intent.status == "succeeded"
        assert intent.commit_sha == out["head_sha"]

    # 4. Replaying the executed approval fails closed.
    with pytest.raises(approvals.ApprovalError, match="already executed"):
        approvals.request(
            db,
            ApprovalRequest(
                kind="branch_push",
                repository=REPO,
                pin=diff_hash,
                subject_id=job_id,
                branch=branch,
                commit_sha=None,
                parent_sha=base,
                base_sha=base,
                diff_hash=diff_hash,
                risk_tier="medium",
                title="Replay attempt",
            ),
            "repair",
        )


@pytest.mark.anyio
async def test_mismatched_and_expired_branch_push_approval_fail_closed(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    job_id, _, diff_hash = _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = repair_service._deterministic_branch(  # type: ignore[attr-defined]
        "fix", "outside-tsconfig", "abcdef0123456789abcdef0123456789", job_id
    )
    bad_id, _ = approvals.request(
        db,
        ApprovalRequest(
            kind="branch_push",
            repository=REPO,
            pin=diff_hash,
            subject_id=job_id,
            branch="nexus/fix/wrong-branch",
            commit_sha=None,
            parent_sha=base,
            base_sha=base,
            diff_hash=diff_hash,
            risk_tier="medium",
            title="Wrong branch binding",
        ),
        "repair",
    )
    approvals.decide(db, bad_id, "approve", "owner", "Approved wrong branch")
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="unused approval pinned"):
            await repair_service.push_feature_branch(
                settings, db, job_id, writer=w, reader=r, approval_id=bad_id
            )
    assert set(remote.repos[REPO].refs) == {"main"}

    past = datetime.now(UTC) - timedelta(days=2)
    exp_id, _ = approvals.request(
        db,
        ApprovalRequest(
            kind="branch_push",
            repository=REPO,
            pin="f" * 64,
            subject_id=job_id,
            branch=branch,
            commit_sha=None,
            parent_sha=base,
            base_sha=base,
            diff_hash="f" * 64,
            risk_tier="medium",
            title="Expired approval",
        ),
        "repair",
    )
    approvals.decide(db, exp_id, "approve", "owner", "Approved then expired")
    with db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at = :ts WHERE id = :id"),
            {"ts": past.strftime("%Y-%m-%d %H:%M:%S"), "id": exp_id},
        )
    assert (
        approvals.claim_atomic(
            db,
            exp_id,
            kind="branch_push",
            repository=REPO,
            pin="f" * 64,
            subject_id=job_id,
            branch=branch,
            commit_sha=None,
            parent_sha=base,
            base_sha=base,
            diff_hash="f" * 64,
        )
        is None
    )


def test_sqlite_trigger_allows_branch_push_and_rejects_unknown_kind(db: Database) -> None:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO approvals "
                "(created_at, kind, repository, pin, risk_tier, title, details, status, "
                "requested_by, expires_at, result) "
                "VALUES (:ts, 'branch_push', :r, :p, 'medium', 't', '{}', 'pending', 'test', "
                "'2099-01-01 00:00:00', '{}')"
            ),
            {"ts": now_str, "r": REPO, "p": "1" * 64},
        )
    with (
        pytest.raises(IntegrityError, match="invalid approval initial state"),
        db.engine.begin() as conn,
    ):
        conn.execute(
            text(
                "INSERT INTO approvals "
                "(created_at, kind, repository, pin, risk_tier, title, details, status, "
                "requested_by, expires_at, result) "
                "VALUES (:ts, 'delete_repo', :r, :p, 'high', 't', '{}', 'pending', 'test', "
                "'2099-01-01 00:00:00', '{}')"
            ),
            {"ts": now_str, "r": REPO, "p": "2" * 64},
        )
    with db.session() as s:
        assert s.scalars(select(Approval.kind)).all() == ["branch_push"]


@pytest.mark.anyio
async def test_reconcile_branch_absent_finalizes_branch_push_approval(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    job_id, _, diff_hash = _seed_eslint_job(db, base)
    _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/outside-tsconfig-1"
    ap_id, _ = approvals.request(
        db,
        ApprovalRequest(
            kind="branch_push",
            repository=REPO,
            pin=diff_hash,
            subject_id=job_id,
            branch=branch,
            commit_sha=None,
            parent_sha=base,
            base_sha=base,
            diff_hash=diff_hash,
            risk_tier="medium",
            title="Reconcile absent branch",
        ),
        "repair",
    )
    approvals.decide(db, ap_id, "approve", "owner", "Approved for push")
    claimed = approvals.claim_atomic(
        db,
        ap_id,
        kind="branch_push",
        repository=REPO,
        pin=diff_hash,
        subject_id=job_id,
        branch=branch,
        commit_sha=None,
        parent_sha=base,
        base_sha=base,
        diff_hash=diff_hash,
        intent_operation_id="op-branch-absent-1",
        intent_job_id=job_id,
    )
    assert claimed is not None
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == "op-branch-absent-1")
        ).one()
        intent.status = "uncertain"
        jr = s.get(RepairJob, job_id)
        assert jr is not None
        jr.status = "uncertain"
        approvals.mark_uncertain_in_session(s, ap_id, error="network lost")

    async with reader_for(remote) as r:
        res = await repair_service.reconcile_operation_intent(db, r, "op-branch-absent-1")
    assert res["status"] == "failed"
    assert res["outcome"] == "branch_absent"
    ap_after = approvals.get(db, ap_id)
    assert ap_after is not None and ap_after["status"] == "failed"


def test_generator_prompt_loads_tsconfig_vitest_json(tmp_path: Path) -> None:
    api_dir = tmp_path / "apps" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "vitest.config.ts").write_text("export default {};\n", encoding="utf-8")
    (api_dir / "tsconfig.json").write_text('{"include": ["src/**/*"]}\n', encoding="utf-8")
    (api_dir / "tsconfig.vitest.json").write_text(
        '{"extends": "./tsconfig.json", "include": ["vitest.config.ts", "vitest.pg.config.ts"]}\n',
        encoding="utf-8",
    )
    (api_dir / "eslint.config.mjs").write_text(ESLINT_OLD, encoding="utf-8")

    finding = FindingContext(
        "eslint",
        "outside-tsconfig",
        "low",
        'Parsing error: "parserOptions.project" file not found: vitest.config.ts',
        "apps/api/vitest.config.ts",
        None,
    )
    prompt = build_prompt(tmp_path, finding, [], None)
    assert '<file path="apps/api/tsconfig.vitest.json"' in prompt
    assert '"vitest.pg.config.ts"' in prompt
    assert '<file path="apps/api/eslint.config.mjs"' in prompt
    assert '<file path="apps/api/tsconfig.json"' in prompt


def test_write_policy_still_rejects_unapproved_medium_push_directly(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    wp = WritePolicy(settings, db)
    dec = wp.autonomy.decide_branch_push(
        REPO, category="lint", risk_tier="medium", files=1, lines=2
    )
    assert dec.permission == "approval"


@pytest.mark.anyio
async def test_oversized_low_risk_patch_cannot_bypass_max_lines_via_writer(
    tmp_path: Path, db: Database
) -> None:
    old_py = "def base() -> int:\n    return 0\n"
    extra_lines = "".join(f"def f_{i}() -> int:\n    return {i}\n" for i in range(31))
    new_py = old_py + extra_lines  # 62 added lines on a plain .py file (> max_lines=60)
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"src/helper.py": old_py})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/oversized-low-risk"
    remote.repos[REPO].refs[branch] = base
    writes_before = len(remote.writes())

    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="max_lines=60"):
            await w.commit_files(
                REPO,
                branch,
                "main",
                base,
                {"src/helper.py": new_py},
                "oversized low-risk bypass attempt",
            )
    assert len(remote.writes()) == writes_before
    assert remote.repos[REPO].refs[branch] == base


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mismatch_field",
    ["repository", "subject_id", "branch", "base_sha", "parent_sha", "diff_hash"],
)
async def test_branch_push_approval_rejects_every_pinned_field_mismatch(
    tmp_path: Path, db: Database, mismatch_field: str
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"apps/api/eslint.config.mjs": ESLINT_OLD})
    job_id, _, diff_hash = _seed_eslint_job(db, base)
    _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/outside-tsconfig-pin"
    other_repo = f"{OWNER}/other-repo"
    other_sha = "a" * 40
    other_hash = "b" * 64

    req_kwargs: dict[str, Any] = {
        "kind": "branch_push",
        "repository": REPO,
        "pin": diff_hash,
        "subject_id": job_id,
        "branch": branch,
        "commit_sha": None,
        "parent_sha": base,
        "base_sha": base,
        "diff_hash": diff_hash,
        "risk_tier": "medium",
        "title": f"Pin test {mismatch_field}",
    }
    ap_id, _ = approvals.request(db, ApprovalRequest(**req_kwargs), "repair")
    approvals.decide(db, ap_id, "approve", "owner", f"Pin mismatch test {mismatch_field}")

    claim_kwargs: dict[str, Any] = {
        "kind": "branch_push",
        "repository": REPO,
        "pin": diff_hash,
        "subject_id": job_id,
        "branch": branch,
        "commit_sha": None,
        "parent_sha": base,
        "base_sha": base,
        "diff_hash": diff_hash,
    }
    if mismatch_field == "repository":
        claim_kwargs["repository"] = other_repo
    elif mismatch_field == "subject_id":
        claim_kwargs["subject_id"] = job_id + 999
    elif mismatch_field == "branch":
        claim_kwargs["branch"] = "nexus/fix/different-branch"
    elif mismatch_field == "base_sha":
        claim_kwargs["base_sha"] = other_sha
    elif mismatch_field == "parent_sha":
        claim_kwargs["parent_sha"] = other_sha
    elif mismatch_field == "diff_hash":
        claim_kwargs["diff_hash"] = other_hash
        claim_kwargs["pin"] = other_hash

    assert approvals.claim_atomic(db, ap_id, **claim_kwargs) is None
    ap_after = approvals.get(db, ap_id)
    assert ap_after is not None and ap_after["status"] == "approved"


@pytest.mark.anyio
async def test_writer_fails_closed_on_unsupported_existing_file_encoding(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"src/large.py": "x = 1\n"})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/unsupported-encoding"
    remote.repos[REPO].refs[branch] = base
    remote.inject.append(
        (
            "GET",
            rf"/repos/{REPO}/contents/src/large\.py$",
            httpx.Response(200, json={"type": "file", "encoding": "none", "content": ""}),
        )
    )
    writes_before = len(remote.writes())

    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="unsupported contents response or encoding"):
            await w.commit_files(
                REPO,
                branch,
                "main",
                base,
                {"src/large.py": "x = 2\n"},
                "update large file",
            )
    assert len(remote.writes()) == writes_before
    assert remote.repos[REPO].refs[branch] == base


@pytest.mark.anyio
async def test_writer_fails_closed_on_existing_file_unicode_decode_error(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"src/raw.py": "x = 1\n"})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/bad-utf8"
    remote.repos[REPO].refs[branch] = base
    bad_b64 = base64.b64encode(b"\xff\xfe\x80\x81").decode("ascii")
    remote.inject.append(
        (
            "GET",
            rf"/repos/{REPO}/contents/src/raw\.py$",
            httpx.Response(200, json={"type": "file", "encoding": "base64", "content": bad_b64}),
        )
    )
    writes_before = len(remote.writes())

    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="unreadable or non-UTF-8 content"):
            await w.commit_files(
                REPO,
                branch,
                "main",
                base,
                {"src/raw.py": "x = 2\n"},
                "update non-utf8 file",
            )
    assert len(remote.writes()) == writes_before
    assert remote.repos[REPO].refs[branch] == base


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("payload", "err_match"),
    [
        ({"type": "file", "encoding": "none", "content": ""}, "unsupported contents response"),
        (
            {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(b"\xff\xfe").decode("ascii"),
            },
            "unreadable or non-UTF-8 content",
        ),
    ],
)
async def test_writer_fails_closed_on_deleting_unreadable_existing_file(
    tmp_path: Path, db: Database, payload: dict[str, str], err_match: str
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"src/blob.py": "x = 1\n"})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/delete-unreadable"
    remote.repos[REPO].refs[branch] = base
    remote.inject.append(
        ("GET", rf"/repos/{REPO}/contents/src/blob\.py$", httpx.Response(200, json=payload))
    )
    writes_before = len(remote.writes())

    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match=err_match):
            await w.commit_files(
                REPO,
                branch,
                "main",
                base,
                {"src/blob.py": None},
                "delete unreadable file",
            )
    assert len(remote.writes()) == writes_before
    assert remote.repos[REPO].refs[branch] == base


@pytest.mark.anyio
async def test_writer_allows_genuine_404_new_file_when_within_policy(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(REPO, {"src/existing.py": "def ok() -> int:\n    return 1\n"})
    _seed_eslint_job(db, base)
    settings = _enable_mode3(tmp_path, db, max_risk="low")
    branch = "nexus/fix/new-file-404"
    remote.repos[REPO].refs[branch] = base

    new_content = "def helper() -> int:\n    return 42\n"
    async with writer_for(remote, settings, db) as w:
        commit = await w.commit_files(
            REPO,
            branch,
            "main",
            base,
            {"src/new_helper.py": new_content},
            "add small low-risk helper",
        )
    assert remote.repos[REPO].refs[branch] == commit.sha
    assert remote.files_at(REPO, branch)["src/new_helper.py"] == new_content
