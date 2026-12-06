from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from nexus.config import Settings
from nexus.db.backup import BackupError, backup_database, backup_dir
from nexus.db.models import AuditLog, Job
from nexus.db.session import Database
from tests.unit.test_repair import settings_for


def make_db(tmp_path: Path) -> tuple[Database, Settings]:
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    return db, settings


def test_backup_is_consistent_and_complete(tmp_path: Path) -> None:
    db, settings = make_db(tmp_path)
    with db.session() as s:
        s.add(Job(kind="scan", target="o/a", status="queued"))
    result = backup_database(settings, db, keep=3)
    assert result.path.parent == backup_dir(settings)
    con = sqlite3.connect(result.path)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT kind, target FROM jobs").fetchall() == [("scan", "o/a")]
    finally:
        con.close()
    with db.session() as s:
        assert s.scalars(select(AuditLog.action).where(AuditLog.action == "db.backup")).first()
    db.dispose()


def test_rotation_keeps_newest_and_ignores_foreign_files(tmp_path: Path) -> None:
    db, settings = make_db(tmp_path)
    start = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)
    folder = backup_dir(settings)
    folder.mkdir(parents=True)
    (folder / "keep-me.db").write_text("not a NEXUS backup", encoding="utf-8")
    for day in range(5):
        backup_database(settings, db, keep=3, now=start + timedelta(days=day))
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["keep-me.db", "nexus-20261203-020000.db", "nexus-20261204-020000.db",
                     "nexus-20261205-020000.db"]
    with pytest.raises(BackupError):
        backup_database(settings, db, keep=0)
    db.dispose()


def test_failed_copy_leaves_no_partial_backup(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    db, settings = make_db(tmp_path)

    class Boom(sqlite3.Connection):
        def backup(self, *args: object, **kwargs: object) -> None:  # type: ignore[override]
            raise sqlite3.OperationalError("disk I/O error")

    real_connect = sqlite3.connect
    monkeypatch.setattr("nexus.db.backup.sqlite3.connect",
                        lambda path, **kw: real_connect(path, factory=Boom, **kw))
    with pytest.raises(sqlite3.OperationalError):
        backup_database(settings, db)
    assert list(backup_dir(settings).glob("nexus-*.db")) == []
    db.dispose()


async def _run_cycle(settings: Settings, db: Database) -> int:
    import argparse

    from nexus import cli

    return await cli._ops(settings, db, argparse.Namespace(command="cycle", max_jobs=None))  # noqa: SLF001


def test_cycle_continues_when_backup_raises_a_database_error(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from sqlalchemy.exc import OperationalError

    db, settings = make_db(tmp_path)
    ran: list[str] = []

    def broken_backup(*_a: object, **_k: object) -> None:
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        ran.append("worker")
        return {"succeeded": 0, "failed": 0, "retried": 0, "stopped": 0}

    monkeypatch.setattr("nexus.db.backup.backup_database", broken_backup)
    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle",
                        lambda *_a: ran.append("plan") or [])
    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)
    assert asyncio.run(_run_cycle(settings, db)) == 0
    assert ran == ["plan", "worker"]
    db.dispose()


def test_restore_drill_checks_the_newest_backup_without_touching_it(tmp_path: Path) -> None:
    from nexus.db.backup import verify_restore

    db, settings = make_db(tmp_path)
    with pytest.raises(BackupError, match="no backup"):
        verify_restore(settings, db)
    with db.session() as s:
        s.add(Job(kind="scan", target="o/a", status="queued"))
    made = backup_database(settings, db, keep=3)
    before = made.path.read_bytes()
    result = verify_restore(settings, db)
    assert result["ok"] is True and result["integrity"] == "ok"
    assert result["audit_chain_ok"] is True and result["live_tables_smaller_than_backup"] == []
    assert made.path.read_bytes() == before  # the backup itself is never opened for writing
    with db.session() as s:
        assert s.scalars(select(AuditLog.action).where(
            AuditLog.action == "db.restore_verified")).first()
        s.query(Job).delete()  # simulate data loss after the backup
    assert verify_restore(settings, db)["live_tables_smaller_than_backup"] == ["jobs"]
    db.dispose()


def test_restore_drill_detects_a_tampered_audit_chain(tmp_path: Path) -> None:
    from nexus.db.backup import verify_restore

    db, settings = make_db(tmp_path)
    backup_database(settings, db, keep=3)  # leaves one audit entry in the live database
    made = backup_database(settings, db, keep=3, now=datetime.now(UTC) + timedelta(seconds=5))
    con = sqlite3.connect(made.path)
    assert con.execute("UPDATE audit_logs SET actor = 'mallory'").rowcount
    con.commit()
    con.close()
    with pytest.raises(BackupError, match="restore drill failed"):
        verify_restore(settings, db, made.path)
    db.dispose()


def test_rotate_logs_keeps_a_bounded_history(tmp_path: Path) -> None:
    from nexus.logging_setup import rotate_logs

    big, small = tmp_path / "scheduler.log", tmp_path / "api.log"
    other = tmp_path / "nexus.jsonl"  # handled by its own RotatingFileHandler
    for generation in range(4):
        big.write_text(f"gen{generation}" * 10, encoding="utf-8")
        small.write_text("x", encoding="utf-8")
        other.write_text("y" * 100, encoding="utf-8")
        assert rotate_logs(tmp_path, max_bytes=20, keep=2)["rotated"] == ["scheduler.log"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "api.log", "nexus.jsonl", "scheduler.log.1", "scheduler.log.2"]
    assert (tmp_path / "scheduler.log.1").read_text(encoding="utf-8").startswith("gen3")
    assert (tmp_path / "scheduler.log.2").read_text(encoding="utf-8").startswith("gen2")
    assert rotate_logs(tmp_path / "missing") == {"rotated": [], "skipped": []}
