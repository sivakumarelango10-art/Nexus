"""Engine/session management. SQLite runs in WAL mode with foreign keys enforced."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from nexus.db.models import Base


def _sqlite_path(url: str) -> Path | None:
    prefix = "sqlite:///"
    if url.startswith(prefix) and ":memory:" not in url:
        return Path(url[len(prefix) :])
    return None


class Database:
    def __init__(self, url: str) -> None:
        path = _sqlite_path(url)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.engine: Engine = create_engine(url, future=True)
        if url.startswith("sqlite"):
            event.listen(self.engine, "connect", _sqlite_pragmas)
        self._factory = sessionmaker(self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        Base.metadata.create_all(self.engine)
        self._add_missing_columns()
        self._ensure_guards_and_indexes()

    def _ensure_guards_and_indexes(self) -> None:
        """Create additive partial unique indexes and immutability triggers."""
        if self.engine.dialect.name != "sqlite":
            return
        statements = (
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_approvals_active_pin "
            "ON approvals (kind, repository, pin) "
            "WHERE status IN ('pending', 'approved', 'executing')",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_operation_intents_active_target "
            "ON operation_intents (kind, repository, branch) "
            "WHERE branch IS NOT NULL AND status IN "
            "('pending', 'executing', 'uncertain', 'reconciliation_required')",
            "CREATE TRIGGER IF NOT EXISTS trg_approvals_immutable_pins "
            "BEFORE UPDATE ON approvals "
            "WHEN OLD.status != 'pending' AND ("
            "NEW.kind != OLD.kind OR "
            "NEW.repository != OLD.repository OR "
            "IFNULL(NEW.subject_id, -1) != IFNULL(OLD.subject_id, -1) OR "
            "NEW.pin != OLD.pin OR "
            "IFNULL(NEW.branch, '') != IFNULL(OLD.branch, '') OR "
            "IFNULL(NEW.commit_sha, '') != IFNULL(OLD.commit_sha, '') OR "
            "IFNULL(NEW.parent_sha, '') != IFNULL(OLD.parent_sha, '') OR "
            "IFNULL(NEW.base_sha, '') != IFNULL(OLD.base_sha, '') OR "
            "IFNULL(NEW.diff_hash, '') != IFNULL(OLD.diff_hash, '')"
            ") BEGIN "
            "SELECT RAISE(ABORT, 'approval bindings are immutable after authorization'); "
            "END",
        )
        with self.engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))

    def _add_missing_columns(self) -> None:
        """Additive-only schema upgrade: create nullable columns added after a table existed.

        Never drops, renames or rewrites data (irreversible changes need an explicit migration).
        """
        inspector = inspect(self.engine)
        with self.engine.begin() as conn:
            for table in Base.metadata.sorted_tables:
                if not inspector.has_table(table.name):
                    continue
                existing = {c["name"] for c in inspector.get_columns(table.name)}
                for column in table.columns:
                    if column.name in existing:
                        continue
                    if not column.nullable:
                        raise RuntimeError(
                            f"{table.name}.{column.name} is NOT NULL and missing; "
                            "write an explicit migration"
                        )
                    col_type = column.type.compile(dialect=self.engine.dialect)
                    conn.execute(
                        text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}')
                    )

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self._factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()


def _sqlite_pragmas(dbapi_conn, _record) -> None:  # type: ignore[no-untyped-def]
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()
