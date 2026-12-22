"""An approval nobody answered in time must stop asking, and the owner must be able to have it
asked again (2026-12-23: approval #4 stayed "pending" for good, and Approve always failed)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nexus.api.app import create_app
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalError, ApprovalRequest
from nexus.config import Settings
from nexus.db.models import Approval, Job, ProjectIdea
from nexus.db.session import Database

REPO = "o/new-tool"
TOKEN = "test-control-token"


def _ask(db: Database, *, overdue: bool = False, subject_id: int | None = None) -> int:
    approval_id, _created = approvals.request(db, ApprovalRequest(
        kind="create_repo", repository=REPO, pin="new-tool", subject_id=subject_id,
        title="Create private repository new-tool"), "test")
    if overdue:
        with db.session() as s:
            row = s.get(Approval, approval_id)
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    return approval_id


def _raw_status(db: Database, approval_id: int) -> str:
    with db.session() as s:
        row = s.get(Approval, approval_id)
        assert row is not None
        return row.status


def _idea(db: Database) -> int:
    payload = {"name": "new-tool", "title": "New tool", "template": "python-cli",
               "problem": "Notes are hard to find across many folders on one PC",
               "features": ["Index a folder", "Search the index", "Export results"],
               "stack": ["python"], "roadmap": ["Index", "Search", "Export"]}
    with db.session() as s:
        row = ProjectIdea(name="new-tool", title="New tool", template="python-cli",
                          payload=payload, score=4.0, score_reasons=["useful"],
                          roadmap=["Index"])
        s.add(row)
        s.flush()
        return row.id


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings.load(env={"NEXUS_GITHUB_OWNER": "o", "NEXUS_AUTONOMY_MODE": "3",
                              "NEXUS_API_TOKEN": TOKEN},
                         root=tmp_path)


@pytest.fixture
def spawned() -> list[int]:
    return []


@pytest.fixture
def client(settings: Settings, db: Database, spawned: list[int]) -> Any:
    def launch(_s: Settings, _d: Database) -> int:
        spawned.append(1)
        return 4242

    app = create_app(settings, db, health_interval_s=0, worker_launcher=launch)
    with TestClient(app, headers={"X-Nexus-Token": TOKEN}) as c:
        yield c


def test_deciding_too_late_records_the_expiry(db: Database) -> None:
    stale = _ask(db, overdue=True)
    with pytest.raises(ApprovalError, match="expired"):
        approvals.decide(db, stale, "approve", "test", "too late")
    assert _raw_status(db, stale) == "expired"  # not rolled back with the error


def test_overdue_requests_are_not_listed_as_waiting(db: Database) -> None:
    stale = _ask(db, overdue=True)
    assert approvals.list_approvals(db, "pending") == []
    assert approvals.pending_count(db) == 0
    assert [r["id"] for r in approvals.list_approvals(db, "expired")] == [stale]
    assert approvals.list_approvals(db)[0]["status"] == "expired"
    assert _raw_status(db, stale) == "pending"  # reading changes nothing


def test_asking_again_replaces_an_overdue_request(db: Database) -> None:
    stale = _ask(db, overdue=True)
    fresh = _ask(db)
    assert fresh != stale
    assert _raw_status(db, stale) == "expired"
    assert approvals.pending_count(db) == 1


def test_state_does_not_count_overdue_requests(client: TestClient, db: Database) -> None:
    _ask(db, overdue=True)
    assert client.get("/api/state").json()["autonomy"]["pending_approvals"] == 0
    assert client.get("/api/approvals?status=pending").json() == []


def test_approving_during_stop_keeps_the_request_waiting(
        client: TestClient, db: Database, settings: Settings, spawned: list[int]) -> None:
    waiting = _ask(db)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("test", encoding="utf-8")
    resp = client.post(f"/api/approvals/{waiting}/decide",
                       json={"decision": "approve", "reason": "looks good"})
    assert resp.status_code == 409 and "emergency stop" in resp.json()["detail"].lower()
    # still waiting: an approved row with no job behind it would never be carried out
    assert _raw_status(db, waiting) == "pending" and spawned == []
    resp = client.post(f"/api/approvals/{waiting}/decide",
                       json={"decision": "reject", "reason": "not wanted"})
    assert resp.status_code == 200 and _raw_status(db, waiting) == "rejected"


def test_approve_queues_the_work(client: TestClient, db: Database, spawned: list[int]) -> None:
    waiting = _ask(db)
    resp = client.post(f"/api/approvals/{waiting}/decide",
                       json={"decision": "approve", "reason": "looks good"})
    assert resp.status_code == 200 and spawned == [1]
    with db.session() as s:
        job = s.get(Job, resp.json()["job_id"])
        assert job is not None and job.kind == "approval"


def test_ask_again_opens_a_new_request_for_the_same_idea(client: TestClient,
                                                         db: Database) -> None:
    stale = _ask(db, overdue=True, subject_id=_idea(db))
    resp = client.post(f"/api/approvals/{stale}/renew", json={"reason": "asked on dashboard"})
    assert resp.status_code == 200, resp.text
    fresh = resp.json()["approval"]
    assert fresh["id"] != stale and fresh["status"] == "pending"
    assert fresh["kind"] == "create_repo" and fresh["repository"] == REPO
    assert _raw_status(db, stale) == "expired"


def test_only_expired_repository_requests_can_be_asked_again(client: TestClient,
                                                             db: Database) -> None:
    waiting = _ask(db)
    assert client.post(f"/api/approvals/{waiting}/renew",
                       json={"reason": "again please"}).status_code == 409
    assert client.post("/api/approvals/999/renew",
                       json={"reason": "again please"}).status_code == 404
    pr, _ = approvals.request(db, ApprovalRequest(
        kind="open_pr", repository="o/x", pin="p", title="PR"), "test")
    with db.session() as s:
        row = s.get(Approval, pr)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    # a change request is pinned to a diff: NEXUS prepares it again itself
    assert client.post(f"/api/approvals/{pr}/renew",
                       json={"reason": "again please"}).status_code == 409
