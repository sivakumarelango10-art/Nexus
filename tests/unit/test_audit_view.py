"""`nexus audit-log`: a read-only, filtered view of the audit history."""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus import audit
from nexus.cli import main
from nexus.db.session import Database
from nexus.ops.audit_view import audit_history, render
from tests.unit.test_repair import settings_for


def _db(tmp_path: Path) -> Database:
    db = Database(settings_for(tmp_path).database_url)
    db.create_all()
    with db.session() as s:
        audit.append(s, "owner", "approval.decided", "o/alpha", {"decision": "approved"})
        audit.append(s, "scanner", "scan.finished", "o/beta", {"status": "partial"})
        audit.append(s, "owner", "autonomy.mode_set", "o/alpha_x", {"mode": 3})
        audit.append(s, "agent", "approval.requested", "o/beta", {"token": "ghp_" + "a1" * 18})
    return db


def test_newest_first_with_prefix_substring_and_actor_filters(tmp_path: Path) -> None:
    db = _db(tmp_path)
    assert [r["action"] for r in audit_history(db, limit=2)] == [
        "approval.requested", "autonomy.mode_set"]
    assert [r["action"] for r in audit_history(db, action="approval.")] == [
        "approval.requested", "approval.decided"]
    assert {r["target"] for r in audit_history(db, target="ALPHA")} == {"o/alpha", "o/alpha_x"}
    # `_` is literal, not a LIKE wildcard
    assert [r["target"] for r in audit_history(db, target="alpha_")] == ["o/alpha_x"]
    assert [r["actor"] for r in audit_history(db, actor="scan")] == ["scanner"]


def test_details_were_redacted_at_write_time_and_reading_changes_nothing(tmp_path: Path) -> None:
    db = _db(tmp_path)
    shown = render(audit_history(db))
    assert "ghp_" not in shown
    with db.session() as s:
        assert audit.verify(s).ok and audit.verify(s).entries == 4


def test_cli_prints_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                            capsys: pytest.CaptureFixture[str]) -> None:
    db = _db(tmp_path)
    monkeypatch.setenv("NEXUS_DATABASE_URL", db.engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))  # logs stay in tmp_path
    assert main(["audit-log", "--action", "scan."]) == 0
    out = capsys.readouterr().out
    assert "scan.finished" in out and "approval" not in out
