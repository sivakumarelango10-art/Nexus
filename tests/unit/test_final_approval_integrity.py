"""Regression suite for Final Approval and Repository Integrity Remediation (Findings 1-5)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.core.policy import AutonomyPolicy, PolicyViolation
from nexus.creator import service as creator_service
from nexus.creator.service import (
    CreatorError,
    create_approved_project,
    create_project,
    request_creation,
    score_idea,
)
from nexus.creator.templates import render
from nexus.db.models import Approval, OperationIntent, ProjectIdea
from nexus.db.session import Database
from nexus.db.validators import (
    is_nonempty_text,
    is_valid_actor_identifier,
    is_valid_canonical_timestamp,
    parse_canonical_timestamp,
)
from nexus.repair import service as repair_service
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

IDEA: dict[str, Any] = {
    "name": "habit-forge",
    "title": "Habit Forge",
    "problem": "Track daily developer habits cleanly without external trackers.",
    "audience": "Solo engineers",
    "features": ["CLI check-ins", "Streak report"],
    "roadmap": ["Initial scaffold", "Streak analytics"],
    "template": "python-cli",
    "usefulness": 4,
    "novelty": 4,
    "portfolio_fit": 5,
    "difficulty": 2,
}


async def _seed_approved_create_idea(
    tmp_path: Path, db: Database, *, idea: dict[str, Any] | None = None
) -> tuple[Any, int, int, str]:
    settings = settings_for(tmp_path)
    router = FakeRouter([{"ideas": [idea or IDEA]}])
    [idea_id] = await creator_service.generate_ideas(router, db)  # type: ignore[arg-type]
    with db.session() as s:
        row = s.get(ProjectIdea, idea_id)
        assert row is not None
        full = f"{OWNER}/{row.name}"
    ap_id = request_creation(db, settings, idea_id)
    approvals.decide(db, ap_id, "approve", "owner", "approved for integrity test")
    return settings, idea_id, ap_id, full


def _seed_pending_approval(
    db: Database,
    *,
    kind: str = "create_repo",
    repo: str | None = None,
    subject_id: int | None = None,
) -> int:
    target_repo = repo or f"{OWNER}/habit-forge"
    ap_id, _ = approvals.request(
        db,
        ApprovalRequest(
            kind=kind,
            repository=target_repo,
            subject_id=subject_id,
            pin="habit-forge" if kind == "create_repo" else "a" * 40,
            title="Test approval",
        ),
        "test",
    )
    return ap_id


def _seed_create_intent_only(
    tmp_path: Path, db: Database, *, op_id: str, idea_dict: dict[str, Any] | None = None
) -> tuple[str, dict[str, str], dict[str, str]]:
    payload_idea = idea_dict or IDEA
    full = f"{OWNER}/{payload_idea['name']}"
    ap_id = _seed_pending_approval(db, kind="create_repo", repo=full, subject_id=1)
    approvals.decide(db, ap_id, "approve", "owner", "approved for tree reconcile test")
    files = render(payload_idea["template"], score_idea(payload_idea, []).idea)
    file_hashes = {
        f["path"]: str(f["sha256"]) for f in creator_service.file_manifest(files)
    }
    claimed = approvals.claim_atomic(
        db,
        ap_id,
        kind="create_repo",
        repository=full,
        pin=payload_idea["name"],
        subject_id=1,
        intent_operation_id=op_id,
        intent_payload={
            "idea_id": 1,
            "name": payload_idea["name"],
            "template": payload_idea["template"],
            "manifest_sha256": creator_service.manifest_sha256(files),
            "file_hashes": file_hashes,
        },
    )
    assert claimed is not None
    return full, files, file_hashes


# ==============================================================================
# Finding 1 — Strict canonical datetime validation (SQLite + Python parity)
# ==============================================================================
@pytest.mark.parametrize(
    "raw_ts",
    [
        "now",
        "localtime",
        "utc",
        "unixepoch",
        "+1 day",
        "-5 minutes",
        "datetime('now')",
        "2026-02-29 12:00:00",
        "2026-02-30 00:00:00",
        "2026-04-31 10:00:00",
        "2026-13-01 00:00:00",
        "2026-00-10 00:00:00",
        "2026-12-00 00:00:00",
        "2026-12-32 00:00:00",
        "2026-12-01 24:00:00",
        "2026-12-01 12:60:00",
        "2026-12-01 12:00:60",
        "2026/12/01 12:00:00",
        "2026-12-01",
        "2026-1-1 00:00:00",
        "not-a-timestamp",
        "2026-12-01 12:00:00abc",
        " 2026-12-01 12:00:00",
        "2026-12-01 12:00:00 ",
        "2026-12-01\x0b12:00:00",
        "",
        "   ",
        "\t\n\x0b\x0c",
    ],
)
def test_finding1_rejects_invalid_and_relative_datetimes_python_and_sqlite(
    db: Database, raw_ts: str
) -> None:
    assert is_valid_canonical_timestamp(raw_ts) is False
    assert parse_canonical_timestamp(raw_ts) is None

    ap_pending = _seed_pending_approval(db)
    # Raw SQL UPDATE attempting to set invalid decided_at when transitioning pending -> approved
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = 'owner', "
                "decided_at = :ts, reason = 'valid reason' WHERE id = :id"
            ),
            {"ts": raw_ts, "id": ap_pending},
        )

    # Raw SQL UPDATE attempting to set invalid expires_at
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at = :ts WHERE id = :id"),
            {"ts": raw_ts, "id": ap_pending},
        )

    # Raw SQL INSERT attempting invalid expires_at
    with pytest.raises(
        IntegrityError, match="invalid approval initial state"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO approvals "
                "(created_at, kind, repository, pin, risk_tier, title, details, status, "
                "requested_by, expires_at, result) "
                "VALUES ('2026-12-01 00:00:00', 'create_repo', :r, 'habit-forge', 'low', "
                "'Test', '{}', 'pending', 'test', :ts, '{}')"
            ),
            {"r": f"{OWNER}/habit-forge", "ts": raw_ts},
        )


def test_finding1_rejects_null_timestamps_where_required(db: Database) -> None:
    assert is_valid_canonical_timestamp(None) is False
    assert parse_canonical_timestamp(None) is None

    ap_id = _seed_pending_approval(db)
    # NULL expires_at rejected on UPDATE & INSERT
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET expires_at = NULL WHERE id = :id"),
            {"id": ap_id},
        )
    with pytest.raises(
        IntegrityError, match="invalid approval initial state"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO approvals "
                "(created_at, kind, repository, pin, risk_tier, title, details, status, "
                "requested_by, expires_at, result) "
                "VALUES ('2026-12-01 00:00:00', 'create_repo', :r, 'habit-forge', 'low', "
                "'Test', '{}', 'pending', 'test', NULL, '{}')"
            ),
            {"r": f"{OWNER}/habit-forge"},
        )
    # NULL decided_at when approved rejected
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = 'owner', "
                "decided_at = NULL, reason = 'valid reason' WHERE id = :id"
            ),
            {"id": ap_id},
        )


@pytest.mark.parametrize(
    "valid_ts",
    [
        "2026-12-01 12:34:56",
        "2024-02-29 23:59:59",
        "2026-12-01 12:34:56.123456",
        "2026-12-01T12:34:56Z",
        "2026-12-01T12:34:56+00:00",
        "2026-12-01 12:34:56-05:30",
    ],
)
def test_finding1_accepts_canonical_timestamps_python_and_sqlite(
    db: Database, valid_ts: str
) -> None:
    parsed = parse_canonical_timestamp(valid_ts)
    assert is_valid_canonical_timestamp(valid_ts) is True
    assert parsed is not None and parsed.tzinfo == UTC

    ap_id = _seed_pending_approval(db)
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = 'owner', "
                "decided_at = :ts, reason = 'valid timestamp' WHERE id = :id"
            ),
            {"ts": valid_ts, "id": ap_id},
        )
    row = approvals.get(db, ap_id)
    assert row is not None and row["status"] == "approved"


# ==============================================================================
# Finding 2 — Control whitespace & whitespace-only rejection
# ==============================================================================
@pytest.mark.parametrize(
    "bad_actor",
    [
        " ",
        "\t",
        "\n",
        "\r",
        "\x0b",  # vertical tab \v
        "\x0c",  # form feed \f
        " \t\n\r\x0b\x0c ",
        "\xa0",
        "owner\x0bname",
        "owner\x0cname",
        "owner\nname",
        "owner\tname",
        "owner\x00name",
        "owner\x7fname",
        " owner",
        "owner ",
        "",
    ],
)
def test_finding2_rejects_control_and_whitespace_actors_python_and_sqlite(
    db: Database, bad_actor: str
) -> None:
    assert is_valid_actor_identifier(bad_actor) is False

    ap_id = _seed_pending_approval(db)
    with pytest.raises(ApprovalError):
        approvals.decide(db, ap_id, "approve", bad_actor, "valid reason")

    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = :actor, "
                "decided_at = '2026-12-01 12:00:00', reason = 'ok' WHERE id = :id"
            ),
            {"actor": bad_actor, "id": ap_id},
        )


@pytest.mark.parametrize(
    "bad_reason",
    [
        "",
        " ",
        "\t",
        "\n",
        "\r",
        "\x0b",
        "\x0c",
        " \t\n\r\x0b\x0c ",
        "\xa0",
    ],
)
def test_finding2_rejects_whitespace_only_reason_python_and_sqlite(
    db: Database, bad_reason: str
) -> None:
    assert is_nonempty_text(bad_reason) is False

    ap_id = _seed_pending_approval(db)
    with pytest.raises(ApprovalError):
        approvals.decide(db, ap_id, "approve", "owner", bad_reason)

    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = 'owner', "
                "decided_at = '2026-12-01 12:00:00', reason = :reason WHERE id = :id"
            ),
            {"reason": bad_reason, "id": ap_id},
        )


@pytest.mark.parametrize(
    "valid_actor",
    [
        "owner",
        "cli",
        "dashboard",
        "user-1",
        "sec.reviewer@example.com",
    ],
)
def test_finding2_accepts_valid_ordinary_identifiers(db: Database, valid_actor: str) -> None:
    assert is_valid_actor_identifier(valid_actor) is True
    ap_id = _seed_pending_approval(db)
    approvals.decide(db, ap_id, "approve", valid_actor, "Reviewed patch cleanly")
    row = approvals.get(db, ap_id)
    assert row is not None and row["decided_by"] == valid_actor


# ==============================================================================
# Finding 3 — OperationIntent enforcement across create_repo, open_pr, merge, SQL
# ==============================================================================
@pytest.mark.anyio
async def test_finding3_writer_blocks_unclaimed_and_mismatched_intents(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    base = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTONOMY_MODE="3", NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    async with writer_for(remote, settings, db) as w:
        await w.create_branch(FIXTURE, "nexus/fix/f3", base, "main")
        c = await w.commit_files(FIXTURE, "nexus/fix/f3", "main", base, {"calc.py": FIXED}, "fix")

        # 1. open_pr with 'approved' approval but NO claim / NO OperationIntent -> refused
        pr_ap, _ = approvals.request(
            db,
            ApprovalRequest(
                kind="open_pr",
                repository=FIXTURE,
                pin=c.sha,
                branch="nexus/fix/f3",
                commit_sha=c.sha,
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
                title="fix",
            ),
            "test",
        )
        approvals.decide(db, pr_ap, "approve", "owner", "approved PR")
        with pytest.raises(PolicyViolation, match="atomically claimed approval"):
            await w.open_pull_request(
                FIXTURE,
                "nexus/fix/f3",
                "main",
                "fix",
                "body",
                pin=c.sha,
                head_sha=c.sha,
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
            )

        # 2. Claim open_pr with OperationIntent, then test mismatched bindings are refused
        claimed_pr = approvals.claim_atomic(
            db,
            pr_ap,
            kind="open_pr",
            repository=FIXTURE,
            pin=c.sha,
            branch="nexus/fix/f3",
            commit_sha=c.sha,
            parent_sha=base,
            base_sha=base,
            diff_hash="d" * 64,
            intent_operation_id="op-f3-pr-valid",
        )
        assert claimed_pr is not None
        # Mutate intent status via raw SQL to 'pending' -> PolicyViolation
        with db.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE operation_intents SET status = 'pending' "
                    "WHERE operation_id = 'op-f3-pr-valid'"
                )
            )
        with pytest.raises(PolicyViolation):
            await w.open_pull_request(
                FIXTURE,
                "nexus/fix/f3",
                "main",
                "fix",
                "body",
                pin=c.sha,
                head_sha=c.sha,
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
                claimed_approval_id=pr_ap,
            )
        # Restore 'executing' and complete legitimate PR open
        with db.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE operation_intents SET status = 'executing' "
                    "WHERE operation_id = 'op-f3-pr-valid'"
                )
            )
        pr = await w.open_pull_request(
            FIXTURE,
            "nexus/fix/f3",
            "main",
            "fix",
            "body",
            pin=c.sha,
            head_sha=c.sha,
            parent_sha=base,
            base_sha=base,
            diff_hash="d" * 64,
            claimed_approval_id=pr_ap,
        )
        assert int(pr["number"]) == 1

        # 3. merge with 'approved' approval but NO claim / NO OperationIntent -> refused
        merge_ap, _ = approvals.request(
            db,
            ApprovalRequest(
                kind="merge",
                repository=FIXTURE,
                pin=c.sha,
                branch="nexus/fix/f3",
                commit_sha=c.sha,
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
                title="merge fix",
            ),
            "test",
        )
        approvals.decide(db, merge_ap, "approve", "owner", "merge it")
        with pytest.raises(PolicyViolation, match="atomically claimed approval"):
            await w.merge_pull_request(
                FIXTURE,
                1,
                c.sha,
                "merge fix",
                branch="nexus/fix/f3",
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
            )

        # Claim merge without an intent? Must be blocked in writer/policy!
        approvals.claim_atomic(
            db,
            merge_ap,
            kind="merge",
            repository=FIXTURE,
            pin=c.sha,
            branch="nexus/fix/f3",
            commit_sha=c.sha,
            parent_sha=base,
            base_sha=base,
            diff_hash="d" * 64,
            intent_operation_id="op-f3-merge-valid",
        )
        # Duplicate active merge intent on same branch is rejected by DB partial unique index,
        # and mutating the valid merge intent to non-executing blocks merge_pull_request.
        now_iso = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        with pytest.raises(IntegrityError), db.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO operation_intents "
                    "(created_at, updated_at, operation_id, kind, repository, branch, "
                    "commit_sha, parent_sha, base_sha, diff_hash, payload, policy_snapshot, "
                    "result, approval_id, status) "
                    "VALUES (:ts, :ts, 'op-f3-merge-dup', 'merge', :r, 'nexus/fix/f3', "
                    ":sha, :p, :b, :d, '{}', '{}', '{}', :aid, 'executing')"
                ),
                {
                    "ts": now_iso,
                    "r": FIXTURE,
                    "sha": c.sha,
                    "p": base,
                    "b": base,
                    "d": "d" * 64,
                    "aid": merge_ap,
                },
            )
        with db.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE operation_intents SET status = 'uncertain' "
                    "WHERE operation_id = 'op-f3-merge-valid'"
                )
            )
        with pytest.raises(PolicyViolation):
            await w.merge_pull_request(
                FIXTURE,
                1,
                c.sha,
                "merge fix",
                branch="nexus/fix/f3",
                parent_sha=base,
                base_sha=base,
                diff_hash="d" * 64,
                claimed_approval_id=merge_ap,
            )


def test_finding3_sqlite_triggers_block_operation_intent_and_approval_bypasses(
    db: Database,
) -> None:
    repo = FIXTURE
    other_repo = f"{OWNER}/other-repo"
    ap_pending = _seed_pending_approval(db, kind="create_repo", repo=repo)

    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    # 1. INSERT INTO operation_intents attached to a still-pending approval -> rejected
    with pytest.raises(
        IntegrityError, match="invalid operation intent association"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO operation_intents "
                "(created_at, updated_at, operation_id, kind, repository, payload, "
                "policy_snapshot, result, approval_id, status) "
                "VALUES (:ts, :ts, 'op-pending-ap', 'create_repo', :r, '{}', '{}', "
                "'{}', :aid, 'executing')"
            ),
            {"ts": now_str, "r": repo, "aid": ap_pending},
        )

    approvals.decide(db, ap_pending, "approve", "owner", "approved")

    # 2. INSERT INTO operation_intents with mismatched kind or repository -> rejected
    with pytest.raises(
        IntegrityError, match="invalid operation intent association"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO operation_intents "
                "(created_at, updated_at, operation_id, kind, repository, payload, "
                "policy_snapshot, result, approval_id, status) "
                "VALUES (:ts, :ts, 'op-bad-kind', 'merge', :r, '{}', '{}', "
                "'{}', :aid, 'executing')"
            ),
            {"ts": now_str, "r": repo, "aid": ap_pending},
        )
    with pytest.raises(
        IntegrityError, match="invalid operation intent association"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO operation_intents "
                "(created_at, updated_at, operation_id, kind, repository, payload, "
                "policy_snapshot, result, approval_id, status) "
                "VALUES (:ts, :ts, 'op-bad-repo', 'create_repo', :r, '{}', '{}', "
                "'{}', :aid, 'executing')"
            ),
            {"ts": now_str, "r": other_repo, "aid": ap_pending},
        )

    # 3. Direct SQL UPDATE approvals approved -> executing WITHOUT OperationIntent leaves it
    #    unusable by AutonomyPolicy (which requires a matching 'executing' OperationIntent).
    ap_bypass = _seed_pending_approval(db, kind="open_pr", repo=repo)
    approvals.decide(db, ap_bypass, "approve", "owner", "approved")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'executing', claimed_at = :now WHERE id = :aid"
            ),
            {"now": now_str, "aid": ap_bypass},
        )
    assert AutonomyPolicy(settings_for(Path(".")), db).approved(
        "open_pr", repo, "a" * 40, claimed_approval_id=ap_bypass
    ) is None

    # 3b. Direct SQL inserting a mismatched open_pr OperationIntent is blocked by insert guard.
    ap_pr_mismatch, _ = approvals.request(
        db,
        ApprovalRequest(
            kind="open_pr",
            repository=repo,
            pin="b" * 40,
            branch="nexus/fix/expected",
            commit_sha="b" * 40,
            title="Mismatch check",
        ),
        "test",
    )
    approvals.decide(db, ap_pr_mismatch, "approve", "owner", "approved for mismatch check")
    with pytest.raises(
        IntegrityError, match="invalid operation intent association"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO operation_intents "
                "(created_at, updated_at, operation_id, kind, repository, branch, "
                "commit_sha, payload, policy_snapshot, result, approval_id, status) "
                "VALUES (:ts, :ts, 'op-bad-branch', 'open_pr', :r, 'nexus/fix/wrong', "
                ":sha, '{}', '{}', '{}', :aid, 'executing')"
            ),
            {"ts": now_str, "r": repo, "sha": "b" * 40, "aid": ap_pr_mismatch},
        )

    # 4. Proper claim_atomic creates linked intent + executing approval; SQL cannot tamper bindings
    claimed = approvals.claim_atomic(
        db,
        ap_pending,
        kind="create_repo",
        repository=repo,
        pin="habit-forge",
        subject_id=None,
        intent_operation_id="op-bind-guard",
        intent_payload={"idea_id": None, "name": "habit-forge"},
    )
    assert claimed is not None

    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET repository = :r "
                "WHERE operation_id = 'op-bind-guard'"
            ),
            {"r": other_repo},
        )
    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET kind = 'open_pr' "
                "WHERE operation_id = 'op-bind-guard'"
            ),
        )

    # 5. SQL cannot transition approvals executing -> executed when an unresolved/uncertain intent
    #    or no intent matches, and cannot mutate bindings on the intent.
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET status = 'uncertain' "
                "WHERE operation_id = 'op-bind-guard'"
            )
        )
    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'executed', executed_at = :now WHERE id = :aid"
            ),
            {"now": now_str, "aid": ap_pending},
        )


@pytest.mark.anyio
async def test_finding3_legitimate_end_to_end_pr_and_merge_workflows_intact(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(
        tmp_path, NEXUS_AUTO_OPEN_PR="false", NEXUS_AUTO_MERGE="false"
    )
    AutonomyPolicy(settings, db).set_repository(
        FIXTURE, "test", "finding 3 e2e", fields={"mode": 3}
    )

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        fixed = await repair_service.repair_finding(
            settings,
            db,
            finding_id,
            router=FakeRouter([GOOD]),  # type: ignore[arg-type]
            writer=w,
            reader=r,
        )
        assert fixed.status == "awaiting_approval"
        assert fixed.job_id is not None

        [pr_ap] = approvals.list_approvals(db, "pending")
        approvals.decide(db, pr_ap["id"], "approve", "owner", "approved PR")
        pr_res = await repair_service.open_approved_pr(
            settings, db, fixed.job_id, writer=w, reader=r
        )
        assert pr_res.status == "pr_opened"

        # Request & approve merge through the standard decoupled merge workflow
        gate_wait = await repair_service.merge_approved_pr(
            settings, db, fixed.job_id, writer=w, reader=r
        )
        assert gate_wait.status == "pr_opened"
        merge_ap = next(
            a for a in approvals.list_approvals(db, "pending") if a["kind"] == "merge"
        )
        approvals.decide(db, merge_ap["id"], "approve", "owner", "approved merge")
        merge_res = await repair_service.merge_approved_pr(
            settings, db, fixed.job_id, writer=w, reader=r
        )
        assert merge_res.status == "merged"

    with db.session() as s:
        intents = list(
            s.scalars(select(OperationIntent).order_by(OperationIntent.id.asc()))
        )
        assert [it.kind for it in intents] == ["branch_push", "open_pr", "merge"]
        assert all(it.status == "succeeded" for it in intents)


# ==============================================================================
# Finding 4 — Remote Git tree validation in _reconcile_create_repo()
# ==============================================================================
def _expected_tree_entries(files: dict[str, str]) -> list[dict[str, str]]:
    def _sha(kind: str, data: str) -> str:
        return hashlib.sha1(f"{kind}\0{data}".encode()).hexdigest()  # noqa: S324

    dirs: set[str] = set()
    for p in files:
        parent = PurePosixPath(p).parent
        while str(parent) not in ("", "."):
            dirs.add(str(parent))
            parent = parent.parent
    out = [
        {"path": d, "mode": "040000", "type": "tree", "sha": _sha("dir", d)}
        for d in sorted(dirs)
    ]
    out.extend(
        {"path": p, "mode": "100644", "type": "blob", "sha": _sha("blob", txt)}
        for p, txt in sorted(files.items())
    )
    return out


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mutator_name", "expected_outcome"),
    [
        ("gitlink_commit", "unexpected_submodule_or_gitlink"),
        ("gitlink_mode_on_blob", "unexpected_submodule_or_gitlink"),
        ("gitmodules_file", "unexpected_submodule_or_gitlink"),
        ("executable_blob_mode", "unexpected_tree_entry_mode"),
        ("symlink_blob_mode", "unexpected_tree_entry_mode"),
        ("wrong_mode_on_tree", "unexpected_tree_entry_mode"),
        ("unexpected_entry_type", "unexpected_tree_entry_type"),
        ("orphan_remote_directory", "unexpected_remote_directory"),
        ("missing_parent_tree_entry", "missing_expected_directories"),
        ("missing_expected_blob", "missing_expected_files"),
        ("path_traversal", "invalid_tree_entry"),
        ("duplicate_path", "duplicate_tree_entry"),
    ],
)
async def test_finding4_reconcile_create_repo_rejects_malformed_and_submodule_trees(
    tmp_path: Path,
    db: Database,
    mutator_name: str,
    expected_outcome: str,
) -> None:
    op_id = f"op-tree-{mutator_name}"
    full, files, _ = _seed_create_intent_only(tmp_path, db, op_id=op_id)

    remote = FakeRemote()
    base_sha = remote.add_repo(full, {"README.md": "# habit-forge\n"})
    tree_sha = f"{base_sha[:8]}_tree_{mutator_name}"
    entries = _expected_tree_entries(files)

    if mutator_name == "gitlink_commit":
        entries.append({
            "path": "vendor/evil-submodule",
            "mode": "160000",
            "type": "commit",
            "sha": "e" * 40,
        })
    elif mutator_name == "gitlink_mode_on_blob":
        entries.append({
            "path": "sub",
            "mode": "160000",
            "type": "blob",
            "sha": "e" * 40,
        })
    elif mutator_name == "gitmodules_file":
        entries.append({
            "path": ".gitmodules",
            "mode": "100644",
            "type": "blob",
            "sha": "e" * 40,
        })
    elif mutator_name == "executable_blob_mode":
        for idx, e in enumerate(entries):
            if e["type"] == "blob":
                entries[idx] = {**e, "mode": "100755"}
                break
    elif mutator_name == "symlink_blob_mode":
        for idx, e in enumerate(entries):
            if e["type"] == "blob":
                entries[idx] = {**e, "mode": "120000"}
                break
    elif mutator_name == "wrong_mode_on_tree":
        for idx, e in enumerate(entries):
            if e["type"] == "tree":
                entries[idx] = {**e, "mode": "100644"}
                break
    elif mutator_name == "unexpected_entry_type":
        entries.append({
            "path": "tag-entry",
            "mode": "100644",
            "type": "tag",
            "sha": "d" * 40,
        })
    elif mutator_name == "orphan_remote_directory":
        entries.append({
            "path": "unexpected_empty_dir",
            "mode": "040000",
            "type": "tree",
            "sha": "f" * 40,
        })
    elif mutator_name == "missing_parent_tree_entry":
        entries = [e for e in entries if e["type"] != "tree"]
    elif mutator_name == "missing_expected_blob":
        entries = [e for e in entries if e["path"] != "README.md"]
    elif mutator_name == "path_traversal":
        entries.append({
            "path": "../outside",
            "mode": "100644",
            "type": "blob",
            "sha": "a" * 40,
        })
    elif mutator_name == "duplicate_path":
        dup = next(e for e in entries if e["type"] == "blob")
        entries.append(dict(dup))

    remote.repos[full].trees[tree_sha] = dict(files)
    remote.repos[full].tree_entries[tree_sha] = entries
    commit_sha = f"{base_sha[:8]}_commit_{mutator_name}"
    remote.repos[full].commits[commit_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "chore: starter project scaffolded by NEXUS AI",
    }
    remote.repos[full].refs["main"] = commit_sha

    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, op_id)

    assert rec["status"] == "reconciliation_required"
    assert rec["outcome"] == expected_outcome
    with db.session() as s:
        ir = s.scalars(select(OperationIntent).where(OperationIntent.operation_id == op_id)).first()
        assert ir is not None and ir.status == "reconciliation_required"


@pytest.mark.anyio
async def test_finding4_reconcile_create_repo_fails_closed_on_truncated_or_mismatched_tree(
    tmp_path: Path, db: Database
) -> None:
    op_id = "op-tree-truncated"
    full, files, _ = _seed_create_intent_only(tmp_path, db, op_id=op_id)
    remote = FakeRemote()
    base_sha = remote.add_repo(full, {"README.md": "# habit-forge\n"})
    tree_sha = f"{base_sha[:8]}_tree_trunc"
    remote.repos[full].trees[tree_sha] = dict(files)
    commit_sha = f"{base_sha[:8]}_commit_trunc"
    remote.repos[full].commits[commit_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "chore: starter project scaffolded by NEXUS AI",
    }
    remote.repos[full].refs["main"] = commit_sha

    remote.inject.append((
        "GET",
        rf"^/repos/{OWNER}/habit-forge/git/trees/{tree_sha}$",
        httpx.Response(200, json={
            "sha": tree_sha,
            "truncated": True,
            "tree": _expected_tree_entries(files),
        }),
    ))
    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, op_id)

    assert rec["status"] == "reconciliation_required"
    assert rec["outcome"] == "missing_commit_tree"


@pytest.mark.anyio
async def test_finding4_reconcile_create_repo_accepts_valid_nested_tree_with_subdirs(
    tmp_path: Path, db: Database
) -> None:
    op_id = "op-tree-valid-nested"
    full, files, _ = _seed_create_intent_only(tmp_path, db, op_id=op_id)
    remote = FakeRemote()
    base_sha = remote.add_repo(full, {"README.md": "# habit-forge\n"})
    tree_sha = f"{base_sha[:8]}_tree_valid"
    remote.repos[full].trees[tree_sha] = dict(files)
    remote.repos[full].tree_entries[tree_sha] = _expected_tree_entries(files)
    commit_sha = f"{base_sha[:8]}_commit_valid"
    remote.repos[full].commits[commit_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "chore: starter project scaffolded by NEXUS AI",
    }
    remote.repos[full].refs["main"] = commit_sha

    async with reader_for(remote) as r:
        rec = await repair_service.reconcile_operation_intent(db, r, op_id)

    assert rec["status"] == "succeeded"
    assert rec["outcome"] == "matched_scaffold"


# ==============================================================================
# Finding 5 — create_approved_project() / create_project() failure consistency
# ==============================================================================
@pytest.mark.anyio
async def test_finding5_failure_before_full_initialized_returns_failed_and_persists_failed(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_create_idea(tmp_path, db)

    # First, create_project directly failing inside score_idea (BEFORE full/pin_name initialized)
    orig_score = creator_service.score_idea
    calls = 0

    def boom_on_create_project(raw: dict[str, Any], portfolio: list[str]) -> Any:
        nonlocal calls
        calls += 1
        # call 1 is in create_approved_project(); call 2 is inside create_project()
        if calls >= 2:
            raise RuntimeError("boom before full is initialized")
        return orig_score(raw, portfolio)

    monkeypatch.setattr(creator_service, "score_idea", boom_on_create_project)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await create_approved_project(
            settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
        )

    assert out["status"] == "failed"
    assert out["intent_status"] == "failed"
    assert out["approval_status"] == "failed"
    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_id)).first()
        pi = s.get(ProjectIdea, idea_id)
        assert ap is not None and ap.status == "failed"
        assert ir is not None and ir.status == "failed"
        assert pi is not None and pi.status == "proposed"


@pytest.mark.anyio
async def test_finding5_failure_after_full_before_repo_create_attempted_returns_failed(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_create_idea(tmp_path, db)

    async def boom_name_available(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("boom after full initialized but before repo_create_attempted")

    monkeypatch.setattr(creator_service, "name_available", boom_name_available)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await create_approved_project(
            settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
        )

    assert out["status"] == "failed"
    assert out["intent_status"] == "failed"
    assert out["approval_status"] == "failed"
    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_id)).first()
        assert ap is not None and ap.status == "failed"
        assert ir is not None and ir.status == "failed"
    assert remote.writes() == []


@pytest.mark.anyio
async def test_finding5_failure_after_repo_create_attempted_returns_uncertain(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, _full = await _seed_approved_create_idea(tmp_path, db)

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        async def boom_commit(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("boom during scaffold commit after repo_create_attempted")

        monkeypatch.setattr(w, "commit_files", boom_commit)
        out = await create_approved_project(
            settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
        )

    assert out["status"] == "uncertain"
    assert out["intent_status"] == "uncertain"
    assert out["approval_status"] == "uncertain"
    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.approval_id == ap_id)).first()
        assert ap is not None and ap.status == "uncertain"
        assert ir is not None and ir.status == "uncertain"


@pytest.mark.anyio
async def test_finding5_direct_create_project_early_failure_finalizes_claimed_intent(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_create_idea(tmp_path, db)
    op_id = "op-direct-early-fail"
    claimed = approvals.claim_atomic(
        db,
        ap_id,
        kind="create_repo",
        repository=full,
        pin="habit-forge",
        subject_id=idea_id,
        intent_operation_id=op_id,
        intent_payload={"idea_id": idea_id, "name": "habit-forge"},
    )
    assert claimed is not None

    # Mark idea rejected before direct create_project() so CreatorError hits pre-full path
    with db.session() as s:
        pi = s.get(ProjectIdea, idea_id)
        assert pi is not None
        pi.status = "rejected"

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(CreatorError):
            await create_project(
                db, idea_id, writer=w, reader=r, claimed_approval_id=ap_id, operation_id=op_id
            )

    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.operation_id == op_id)).first()
        assert ap is not None and ap.status == "failed"
        assert ir is not None and ir.status == "failed"
        # Audit chain stays valid throughout
        assert audit.verify(s).ok is True


@pytest.mark.anyio
async def test_finding5_create_project_github_502_after_full_returns_uncertain(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, _full = await _seed_approved_create_idea(tmp_path, db)
    remote.inject.append((
        "POST",
        r"^/user/repos$",
        httpx.Response(502, json={"message": "Bad Gateway"}),
    ))

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await create_approved_project(
            settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
        )

    assert out["status"] == "uncertain"
    assert out["intent_status"] == "uncertain"
    assert out["approval_status"] == "uncertain"


@pytest.mark.anyio
async def test_finding5_create_project_refuses_pre_full_when_already_failed_externally(
    tmp_path: Path, db: Database
) -> None:
    remote = FakeRemote()
    settings, idea_id, ap_id, full = await _seed_approved_create_idea(tmp_path, db)
    op_id = "op-preexisting-fail"
    approvals.claim_atomic(
        db,
        ap_id,
        kind="create_repo",
        repository=full,
        pin="habit-forge",
        subject_id=idea_id,
        intent_operation_id=op_id,
        intent_payload={"idea_id": idea_id, "name": "habit-forge"},
    )
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        # Expire claimed approval right now so _verify_claimed_create_intent fails
        with db.session() as s:
            ap = s.get(Approval, ap_id)
            assert ap is not None
            ap.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(PolicyViolation):
            await create_project(
                db, idea_id, writer=w, reader=r, claimed_approval_id=ap_id, operation_id=op_id
            )
    with db.session() as s:
        ap = s.get(Approval, ap_id)
        ir = s.scalars(select(OperationIntent).where(OperationIntent.operation_id == op_id)).first()
        assert ap is not None and ap.status == "failed"
        assert ir is not None and ir.status == "failed"
