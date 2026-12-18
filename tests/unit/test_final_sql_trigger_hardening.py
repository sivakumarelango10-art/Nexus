"""Regression tests for Final SQL Trigger Hardening (Findings 1-3)."""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.creator import service as creator_service
from nexus.creator.service import create_approved_project, request_creation
from nexus.db.models import Approval, OperationIntent, ProjectIdea
from nexus.db.session import Database
from nexus.db.validators import (
    UNICODE_WHITESPACE_CODEPOINTS,
    is_nonempty_text,
    is_valid_actor_identifier,
    sql_nonempty_text_expr,
    sql_valid_actor_expr,
)
from nexus.github.client import RateLimitExhausted
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import FakeRouter, reader_for, settings_for, writer_for

ALL_UNICODE_SPACES: list[str] = [chr(cp) for cp in UNICODE_WHITESPACE_CODEPOINTS]


def _seed_approval(
    db: Database,
    *,
    kind: str = "open_pr",
    pin: str = "a" * 40,
    branch: str | None = "nexus/fix/trig",
    commit_sha: str | None = None,
    subject_id: int | None = 1,
) -> int:
    csha = commit_sha if commit_sha is not None else (pin if kind != "create_repo" else None)
    aid, _ = approvals.request(
        db,
        ApprovalRequest(
            kind=kind,
            repository=f"{OWNER}/trig-repo",
            subject_id=subject_id,
            pin=pin,
            branch=branch if kind != "create_repo" else None,
            commit_sha=csha,
            parent_sha="c" * 40 if kind != "create_repo" else None,
            base_sha="d" * 40 if kind != "create_repo" else None,
            diff_hash="e" * 64 if kind != "create_repo" else None,
            title="Trigger hardening test",
        ),
        "test",
    )
    return aid


def _insert_intent_sql(
    db: Database,
    *,
    operation_id: str,
    approval_id: int,
    status: str,
    error: str | None = None,
    kind: str = "open_pr",
    pin: str = "a" * 40,
    branch: str | None = "nexus/fix/trig",
    subject_id: int | None = 1,
) -> None:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO operation_intents "
                "(created_at, updated_at, operation_id, kind, repository, job_id, branch, "
                "commit_sha, parent_sha, base_sha, diff_hash, payload, policy_snapshot, "
                "result, approval_id, status, error) "
                "VALUES (:ts, :ts, :op, :kind, :repo, :jid, :br, :sha, :psha, :bsha, :dhash, "
                "'{}', '{}', '{}', :aid, :st, :err)"
            ),
            {
                "ts": now_str,
                "op": operation_id,
                "kind": kind,
                "repo": f"{OWNER}/trig-repo",
                "jid": subject_id if kind != "create_repo" else None,
                "br": branch if kind != "create_repo" else None,
                "sha": pin if kind != "create_repo" else None,
                "psha": "c" * 40 if kind != "create_repo" else None,
                "bsha": "d" * 40 if kind != "create_repo" else None,
                "dhash": "e" * 64 if kind != "create_repo" else None,
                "aid": approval_id,
                "st": status,
                "err": error,
            },
        )


# ==============================================================================
# Finding 1 — Immutable approval reason after decision
# ==============================================================================
def test_t1_pending_to_approved_and_rejected_preserve_valid_reasons(db: Database) -> None:
    ap_ok = _seed_approval(db, pin="1" * 40)
    ap_rej = _seed_approval(db, pin="2" * 40)

    approvals.decide(db, ap_ok, "approve", "owner", "Verified diff cleanly")
    approvals.decide(db, ap_rej, "reject", "owner", "Fix misses edge cases")

    row_ok = approvals.get(db, ap_ok)
    row_rej = approvals.get(db, ap_rej)
    assert row_ok is not None and row_ok["reason"] == "Verified diff cleanly"
    assert row_rej is not None and row_rej["reason"] == "Fix misses edge cases"


def test_t1_sql_blocks_mutating_reason_after_approval_and_rejection_and_pending_bypass(
    db: Database,
) -> None:
    ap_pend = _seed_approval(db, pin="3" * 40)
    # Cannot sneak a reason onto a pending row without deciding it.
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET reason = 'sneaky reason' WHERE id = :id"),
            {"id": ap_pend},
        )
    # Cannot insert a pending approval pre-populated with reason.
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    with pytest.raises(
        IntegrityError, match="invalid approval initial state"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO approvals "
                "(created_at, kind, repository, pin, risk_tier, title, details, status, "
                "requested_by, expires_at, reason, result) "
                "VALUES (:ts, 'open_pr', :r, :p, 'low', 't', '{}', 'pending', 'test', "
                "'2099-01-01 00:00:00', 'sneaky', '{}')"
            ),
            {"ts": now_str, "r": f"{OWNER}/trig-repo", "p": "4" * 40},
        )

    # After approve -> reason is immutable across approved, executing, executed.
    ap_app = _seed_approval(db, pin="5" * 40)
    approvals.decide(db, ap_app, "approve", "owner", "Approved initial reason")
    for bad_reason in ("Tampered reason", "   ", "", "\u2003", None):
        with pytest.raises(
            IntegrityError, match="invalid approval lifecycle transition"
        ), db.engine.begin() as conn:
            conn.execute(
                text("UPDATE approvals SET reason = :r WHERE id = :id"),
                {"r": bad_reason, "id": ap_app},
            )

    claimed = approvals.claim_atomic(
        db,
        ap_app,
        kind="open_pr",
        repository=f"{OWNER}/trig-repo",
        pin="5" * 40,
        subject_id=1,
        branch="nexus/fix/trig",
        commit_sha="5" * 40,
        parent_sha="c" * 40,
        base_sha="d" * 40,
        diff_hash="e" * 64,
        intent_operation_id="op-t1-claim",
    )
    assert claimed is not None
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET reason = 'Tampered while executing' WHERE id = :id"),
            {"id": ap_app},
        )

    approvals.mark_executed(db, ap_app, {"pr": 99})
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET reason = 'Tampered after executed' WHERE id = :id"),
            {"id": ap_app},
        )

    # After reject -> reason is immutable too.
    ap_rej = _seed_approval(db, pin="6" * 40)
    approvals.decide(db, ap_rej, "reject", "owner", "Rejected initial reason")
    for bad_reason in ("Rewritten reject reason", " ", None):
        with pytest.raises(
            IntegrityError, match="invalid approval lifecycle transition"
        ), db.engine.begin() as conn:
            conn.execute(
                text("UPDATE approvals SET reason = :r WHERE id = :id"),
                {"r": bad_reason, "id": ap_rej},
            )

    # After uncertain -> reason is immutable too.
    ap_unc = _seed_approval(db, pin="7" * 40, branch="nexus/fix/trig-unc")
    approvals.decide(db, ap_unc, "approve", "owner", "Approved before timeout")
    assert approvals.claim_atomic(
        db,
        ap_unc,
        kind="open_pr",
        repository=f"{OWNER}/trig-repo",
        pin="7" * 40,
        subject_id=1,
        branch="nexus/fix/trig-unc",
        commit_sha="7" * 40,
        parent_sha="c" * 40,
        base_sha="d" * 40,
        diff_hash="e" * 64,
        intent_operation_id="op-t1-unc",
    ) is not None
    approvals.mark_uncertain(db, ap_unc, error="timeout")
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET reason = 'Tampered while uncertain' WHERE id = :id"),
            {"id": ap_unc},
        )

    row_app = approvals.get(db, ap_app)
    row_rej = approvals.get(db, ap_rej)
    assert row_app is not None and row_app["reason"] == "Approved initial reason"
    assert row_rej is not None and row_rej["reason"] == "Rejected initial reason"


# ==============================================================================
# Finding 2 — Complete Unicode whitespace parity (Python + SQLite)
# ==============================================================================
def test_t2_unicode_whitespace_table_matches_full_unicode_definition() -> None:
    unicode_space_or_z = {
        chr(cp)
        for cp in range(0x110000)
        if chr(cp).isspace() or unicodedata.category(chr(cp)).startswith("Z")
    }
    assert set(ALL_UNICODE_SPACES) == unicode_space_or_z
    assert "\u2003" in ALL_UNICODE_SPACES
    assert "\u3000" in ALL_UNICODE_SPACES
    assert "\u0085" in ALL_UNICODE_SPACES


@pytest.mark.parametrize("ws_char", ALL_UNICODE_SPACES)
def test_t2_complete_unicode_whitespace_parity_python_and_sqlite(
    db: Database, ws_char: str
) -> None:
    ac_expr = sql_valid_actor_expr(":v")
    tx_expr = sql_nonempty_text_expr(":v")

    with db.engine.connect() as conn:
        # 1. Single whitespace character must fail both actor and text in Python and SQLite.
        assert is_valid_actor_identifier(ws_char) is False
        assert is_nonempty_text(ws_char) is False
        assert (
            conn.execute(
                text(f"SELECT CASE WHEN ({ac_expr}) THEN 1 ELSE 0 END"), {"v": ws_char}
            ).scalar()
            == 0
        )
        assert (
            conn.execute(
                text(f"SELECT CASE WHEN ({tx_expr}) THEN 1 ELSE 0 END"), {"v": ws_char}
            ).scalar()
            == 0
        )

        # 2. Mixed with EM SPACE (U+2003) and leading/trailing padded actor rejected in both.
        mixed = f"{ws_char}\u2003{ws_char}"
        assert is_valid_actor_identifier(mixed) is False
        assert is_nonempty_text(mixed) is False
        assert (
            conn.execute(
                text(f"SELECT CASE WHEN ({ac_expr}) THEN 1 ELSE 0 END"), {"v": mixed}
            ).scalar()
            == 0
        )
        assert (
            conn.execute(
                text(f"SELECT CASE WHEN ({tx_expr}) THEN 1 ELSE 0 END"), {"v": mixed}
            ).scalar()
            == 0
        )

        for padded in (f"{ws_char}owner", f"owner{ws_char}"):
            assert is_valid_actor_identifier(padded) is False
            assert (
                conn.execute(
                    text(f"SELECT CASE WHEN ({ac_expr}) THEN 1 ELSE 0 END"), {"v": padded}
                ).scalar()
                == 0
            )

        # 3. Embedded control chars or non-ASCII Unicode separators fail actor check identically.
        if ord(ws_char) < 32 or ord(ws_char) >= 0x80:
            embedded = f"owner{ws_char}name"
            assert is_valid_actor_identifier(embedded) is False
            assert (
                conn.execute(
                    text(f"SELECT CASE WHEN ({ac_expr}) THEN 1 ELSE 0 END"), {"v": embedded}
                ).scalar()
                == 0
            )

    # 4. Trigger & decide() end-to-end rejection for ws_char on decided_by/reason.
    ap_id = _seed_approval(db, pin=f"{ord(ws_char):040x}")
    with pytest.raises(ApprovalError):
        approvals.decide(db, ap_id, "approve", ws_char, "Valid reason text")
    with pytest.raises(ApprovalError):
        approvals.decide(db, ap_id, "approve", "owner", ws_char)
    actor_probe = f"owner{ws_char}" if ord(ws_char) < 0x80 else f"own{ws_char}er"
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = :actor, "
                "decided_at = '2026-12-01 12:00:00', reason = 'Valid reason' WHERE id = :id"
            ),
            {"actor": actor_probe, "id": ap_id},
        )
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE approvals SET status = 'approved', decided_by = 'owner', "
                "decided_at = '2026-12-01 12:00:00', reason = :r WHERE id = :id"
            ),
            {"r": f"\u2003{ws_char}", "id": ap_id},
        )


def test_t2_valid_actors_and_reasons_still_succeed_in_python_and_sqlite(db: Database) -> None:
    ac_expr = sql_valid_actor_expr(":v")
    tx_expr = sql_nonempty_text_expr(":v")
    with db.engine.connect() as conn:
        for actor in ("owner", "cli", "dashboard", "user-1"):
            assert is_valid_actor_identifier(actor) is True
            assert conn.execute(
                text(f"SELECT CASE WHEN ({ac_expr}) THEN 1 ELSE 0 END"), {"v": actor}
            ).scalar() == 1
        for reason_text in ("Reviewed patch cleanly", "Line 1\nLine 2\tchecked"):
            assert is_nonempty_text(reason_text) is True
            assert conn.execute(
                text(f"SELECT CASE WHEN ({tx_expr}) THEN 1 ELSE 0 END"), {"v": reason_text}
            ).scalar() == 1


# ==============================================================================
# Finding 3 — OperationIntent sibling-state validation
# ==============================================================================
@pytest.mark.parametrize(
    ("sibling_status", "sibling_error"),
    [
        ("pending", None),
        ("failed", "http 422 validation error"),
        ("failed", "rate_limited: orphaned retry not superseded"),
        ("uncertain", "timeout"),
        ("reconciliation_required", "manual check needed"),
    ],
)
def test_t3_sql_and_python_block_executed_when_conflicting_sibling_intent_exists(
    db: Database, sibling_status: str, sibling_error: str | None
) -> None:
    pin = "b" * 40
    ap_id = _seed_approval(db, pin=pin)
    approvals.decide(db, ap_id, "approve", "owner", "approved for sibling test")
    claimed = approvals.claim_atomic(
        db,
        ap_id,
        kind="open_pr",
        repository=f"{OWNER}/trig-repo",
        pin=pin,
        subject_id=1,
        branch="nexus/fix/trig",
        commit_sha=pin,
        parent_sha="c" * 40,
        base_sha="d" * 40,
        diff_hash="e" * 64,
        intent_operation_id="op-main-succ",
    )
    assert claimed is not None
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET status = 'succeeded' "
                "WHERE operation_id = 'op-main-succ'"
            )
        )

    # Insert conflicting sibling with matching bindings so raw SQL trigger evaluates it.
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    if sibling_status == "failed":
        _insert_intent_sql(
            db,
            operation_id=f"op-sib-{sibling_status}",
            approval_id=ap_id,
            status=sibling_status,
            error=sibling_error,
            pin=pin,
        )
    else:
        # Use create_repo (branch IS NULL) so sibling active rows are allowed.
        ap_cr = _seed_approval(
            db, kind="create_repo", pin="sib-create", branch=None, commit_sha=None
        )
        approvals.decide(db, ap_cr, "approve", "owner", "approved create_repo sibling")
        assert approvals.claim_atomic(
            db,
            ap_cr,
            kind="create_repo",
            repository=f"{OWNER}/trig-repo",
            pin="sib-create",
            subject_id=1,
            intent_operation_id="op-cr-succ",
            intent_payload={"idea_id": 1, "name": "sib-create"},
        ) is not None
        with db.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE operation_intents SET status = 'succeeded' "
                    "WHERE operation_id = 'op-cr-succ'"
                )
            )
        _insert_intent_sql(
            db,
            operation_id=f"op-cr-sib-{sibling_status}",
            approval_id=ap_cr,
            status=sibling_status,
            error=sibling_error,
            kind="create_repo",
            pin="sib-create",
        )
        ap_id = ap_cr

    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET status = 'executed', executed_at = :ts WHERE id = :aid"),
            {"ts": now_str, "aid": ap_id},
        )
    with pytest.raises(ApprovalError):
        approvals.mark_executed(db, ap_id, {"ok": True})


def test_t3_sql_blocks_non_rate_limited_prior_failure_and_duplicate_executing_siblings(
    db: Database,
) -> None:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    # 1. Prior failed intent with non-rate-limited error + newer succeeded intent -> STILL blocked.
    ap_id = _seed_approval(
        db, kind="create_repo", pin="sib-nonrl", branch=None, commit_sha=None
    )
    approvals.decide(db, ap_id, "approve", "owner", "approved nonrl sibling test")
    assert approvals.claim_atomic(
        db,
        ap_id,
        kind="create_repo",
        repository=f"{OWNER}/trig-repo",
        pin="sib-nonrl",
        subject_id=1,
        intent_operation_id="op-nonrl-fail",
        intent_payload={"idea_id": 1, "name": "sib-nonrl"},
    ) is not None
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET status = 'failed', error = 'http 422 rejected' "
                "WHERE operation_id = 'op-nonrl-fail'"
            )
        )
    _insert_intent_sql(
        db,
        operation_id="op-nonrl-succ",
        approval_id=ap_id,
        status="succeeded",
        kind="create_repo",
        pin="sib-nonrl",
    )
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET status = 'executed', executed_at = :ts WHERE id = :aid"),
            {"ts": now_str, "aid": ap_id},
        )
    with pytest.raises(ApprovalError, match="conflicting failed OperationIntent"):
        approvals.mark_executed(db, ap_id, {"ok": True})

    # 2. Duplicate executing sibling intents -> blocked in SQLite and Python.
    ap_dup = _seed_approval(
        db, kind="create_repo", pin="sib-dupexec", branch=None, commit_sha=None
    )
    approvals.decide(db, ap_dup, "approve", "owner", "approved dupexec test")
    assert approvals.claim_atomic(
        db,
        ap_dup,
        kind="create_repo",
        repository=f"{OWNER}/trig-repo",
        pin="sib-dupexec",
        subject_id=1,
        intent_operation_id="op-dup-1",
        intent_payload={"idea_id": 1, "name": "sib-dupexec"},
    ) is not None
    _insert_intent_sql(
        db,
        operation_id="op-dup-2",
        approval_id=ap_dup,
        status="executing",
        kind="create_repo",
        pin="sib-dupexec",
    )
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET status = 'executed', executed_at = :ts WHERE id = :aid"),
            {"ts": now_str, "aid": ap_dup},
        )
    with pytest.raises(ApprovalError, match="conflicting executing OperationIntent"):
        approvals.mark_executed(db, ap_dup, {"ok": True})


@pytest.mark.anyio
async def test_t3_valid_rate_limit_retry_and_reconciliation_workflows_still_succeed(
    tmp_path: Path, db: Database
) -> None:
    idea: dict[str, Any] = {
        "name": "rl-retry-valid",
        "title": "RL Retry Valid",
        "problem": "Ensure legitimate rate-limit retries finalize cleanly after supersession.",
        "audience": "Engineers",
        "features": ["CLI", "Status"],
        "roadmap": ["Scaffold"],
        "template": "python-cli",
        "usefulness": 4,
        "novelty": 4,
        "portfolio_fit": 5,
        "difficulty": 2,
    }
    remote = FakeRemote()
    remote.inject.append((
        "POST",
        r"^/user/repos$",
        httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "rate limit"}),
    ))
    settings = settings_for(tmp_path)
    router = FakeRouter([{"ideas": [idea]}])
    [idea_id] = await creator_service.generate_ideas(router, db)  # type: ignore[arg-type]
    ap_id = request_creation(db, settings, idea_id)
    approvals.decide(db, ap_id, "approve", "owner", "approved retry flow test")

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(RateLimitExhausted):
            await create_approved_project(
                settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
            )
        assert approvals.get(db, ap_id)["status"] == "approved"  # type: ignore[index]

        done = await create_approved_project(
            settings, db, idea_id, approval_id=ap_id, writer=w, reader=r
        )
        assert done["status"] == "created"

    with db.session() as s:
        ap = s.get(Approval, ap_id)
        pi = s.get(ProjectIdea, idea_id)
        intents = list(
            s.scalars(
                select(OperationIntent)
                .where(OperationIntent.approval_id == ap_id)
                .order_by(OperationIntent.id.asc())
            )
        )
        assert ap is not None and ap.status == "executed"
        assert pi is not None and pi.status == "created"
        assert [it.status for it in intents] == ["failed", "succeeded"]


def test_t3_uncertain_to_executed_also_blocks_conflicting_failed_sibling(db: Database) -> None:
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    ap_id = _seed_approval(db, kind="create_repo", pin="unc-sib-fail", branch=None, commit_sha=None)
    approvals.decide(db, ap_id, "approve", "owner", "approved uncertain sibling test")
    assert approvals.claim_atomic(
        db,
        ap_id,
        kind="create_repo",
        repository=f"{OWNER}/trig-repo",
        pin="unc-sib-fail",
        subject_id=1,
        intent_operation_id="op-unc-succ",
        intent_payload={"idea_id": 1, "name": "unc-sib-fail"},
    ) is not None
    approvals.mark_uncertain(db, ap_id, error="timeout")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE operation_intents SET status = 'succeeded' "
                "WHERE operation_id = 'op-unc-succ'"
            )
        )
    _insert_intent_sql(
        db,
        operation_id="op-unc-bad-fail",
        approval_id=ap_id,
        status="failed",
        error="rate_limited: came after success",
        kind="create_repo",
        pin="unc-sib-fail",
    )
    with pytest.raises(
        IntegrityError, match="invalid approval lifecycle transition"
    ), db.engine.begin() as conn:
        conn.execute(
            text("UPDATE approvals SET status = 'executed', executed_at = :ts WHERE id = :aid"),
            {"ts": now_str, "aid": ap_id},
        )
