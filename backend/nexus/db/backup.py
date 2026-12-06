"""Consistent, rotated SQLite backups of the NEXUS database.

Uses SQLite's online backup API, so the copy is consistent even while the API or worker is
writing (WAL mode). Each copy is integrity-checked before it is kept; only files that match the
backup name pattern are ever rotated away.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from nexus import audit
from nexus.config import Settings
from nexus.db.session import Database, _sqlite_path

_NAME = re.compile(r"^nexus-\d{8}-\d{6}\.db$")


class BackupError(RuntimeError):
    pass


@dataclass
class BackupResult:
    path: Path
    size_bytes: int
    kept: int
    removed: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {"file": self.path.name, "size_bytes": self.size_bytes, "kept": self.kept,
                "removed": self.removed}


def backup_dir(settings: Settings) -> Path:
    return settings.data_dir / "backups"


def backup_database(settings: Settings, db: Database, keep: int | None = None,
                    now: datetime | None = None) -> BackupResult:
    keep = settings.backup_keep if keep is None else keep
    if keep < 1:
        raise BackupError("keep must be at least 1")
    source = _sqlite_path(settings.database_url)
    if source is None or not source.exists():
        raise BackupError("backups support the local SQLite database only")
    target_dir = backup_dir(settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"nexus-{stamp}.db"
    if target.exists():
        raise BackupError(f"{target.name} already exists")

    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()
    except BaseException:
        dst.close()
        src.close()
        target.unlink(missing_ok=True)  # never leave a partial copy that looks like a backup
        raise
    dst.close()
    src.close()
    if not result or result[0] != "ok":
        target.unlink(missing_ok=True)
        raise BackupError(f"backup failed the integrity check: {result}")

    existing = sorted(p for p in target_dir.iterdir() if p.is_file() and _NAME.match(p.name))
    removed = []
    for old in existing[: max(0, len(existing) - keep)]:
        old.unlink()
        removed.append(old.name)
    out = BackupResult(target, target.stat().st_size, min(len(existing), keep), removed)
    with db.session() as s:
        audit.append(s, "backup", "db.backup", None, out.to_dict())
    return out


def latest_backup(settings: Settings) -> Path | None:
    folder = backup_dir(settings)
    if not folder.exists():
        return None
    found = sorted(p for p in folder.iterdir() if p.is_file() and _NAME.match(p.name))
    return found[-1] if found else None


def verify_restore(settings: Settings, db: Database, backup: Path | None = None
                   ) -> dict[str, object]:
    """Restore drill: copy a backup to a scratch file, open it as a NEXUS database, run the
    integrity check and the audit-chain verification, and compare table sizes with the live
    database. The live database and the backup file are never modified."""
    from sqlalchemy import func, select

    from nexus.db.models import Base

    backup = backup or latest_backup(settings)
    if backup is None or not backup.exists():
        raise BackupError("no backup to verify; run `nexus backup` first")
    with tempfile.TemporaryDirectory(prefix="nexus-restore-") as tmp:
        scratch = Path(tmp) / "restored.db"
        shutil.copy2(backup, scratch)
        conn = sqlite3.connect(scratch)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
        restored = Database(f"sqlite:///{scratch.as_posix()}")
        try:
            with restored.session() as s:
                chain = audit.verify(s)
                restored_counts = {t.name: int(s.scalar(select(func.count()).select_from(t)) or 0)
                                   for t in Base.metadata.sorted_tables
                                   if restored.engine.dialect.has_table(s.connection(), t.name)}
        finally:
            restored.engine.dispose()
    with db.session() as s:
        live_counts = {t: int(s.scalar(select(func.count()).select_from(
            Base.metadata.tables[t])) or 0) for t in restored_counts}
    # the live database only grows after a backup: fewer live rows means data was lost
    shrunk = sorted(t for t, n in restored_counts.items() if live_counts.get(t, 0) < n
                    and t not in ("system_state",))
    ok = bool(integrity) and integrity[0] == "ok" and chain.ok
    result = {"backup": backup.name, "integrity": integrity[0] if integrity else None,
              "audit_chain_ok": chain.ok, "audit_entries": chain.entries,
              "tables": len(restored_counts), "rows": sum(restored_counts.values()),
              "live_tables_smaller_than_backup": shrunk, "ok": ok}
    with db.session() as s:
        audit.append(s, "backup", "db.restore_verified", None, result)
    if not ok:
        raise BackupError(f"restore drill failed: {result}")
    return result
