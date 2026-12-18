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
        index_statements = (
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_approvals_active_pin "
            "ON approvals (kind, repository, pin) "
            "WHERE status IN ('pending', 'approved', 'executing')",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_operation_intents_active_target "
            "ON operation_intents (kind, repository, branch) "
            "WHERE branch IS NOT NULL AND status IN "
            "('pending', 'executing', 'uncertain', 'reconciliation_required')",
        )
        triggers: tuple[tuple[str, str], ...] = (
            (
                "trg_approvals_immutable_pins",
                "CREATE TRIGGER trg_approvals_immutable_pins "
                "BEFORE UPDATE ON approvals "
                "WHEN ("
                "NEW.kind IS NOT OLD.kind OR "
                "NEW.repository IS NOT OLD.repository OR "
                "NEW.subject_id IS NOT OLD.subject_id OR "
                "NEW.pin IS NOT OLD.pin OR "
                "NEW.branch IS NOT OLD.branch OR "
                "NEW.commit_sha IS NOT OLD.commit_sha OR "
                "NEW.parent_sha IS NOT OLD.parent_sha OR "
                "NEW.base_sha IS NOT OLD.base_sha OR "
                "NEW.diff_hash IS NOT OLD.diff_hash"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'approval bindings are immutable'); "
                "END",
            ),
            (
                "trg_approvals_immutable_lifecycle",
                "CREATE TRIGGER trg_approvals_immutable_lifecycle "
                "BEFORE UPDATE ON approvals "
                "WHEN ("
                "(OLD.status IN ('executed', 'rejected', 'expired', 'failed') "
                "AND NEW.status IS NOT OLD.status) OR "
                "(OLD.status = 'uncertain' "
                "AND NEW.status NOT IN ('uncertain', 'executed', 'failed')) OR "
                "(OLD.status IN ('approved', 'executing') AND NEW.status = 'pending') OR "
                "(OLD.status = 'executing' AND NEW.status = 'approved' "
                "AND NEW.claimed_at IS NOT NULL) OR "
                "(OLD.status != 'pending' AND NEW.expires_at > OLD.expires_at) OR "
                "(OLD.decided_by IS NOT NULL AND "
                "(NEW.decided_by IS NOT OLD.decided_by "
                "OR NEW.decided_at IS NOT OLD.decided_at))"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'invalid approval lifecycle transition'); "
                "END",
            ),
        )
        with self.engine.begin() as conn:
            for stmt in index_statements:
                conn.execute(text(stmt))
            for name, ddl in triggers:
                existing_sql = conn.execute(
                    text("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=:n"),
                    {"n": name},
                ).scalar()
                if existing_sql != ddl:
                    conn.execute(text(f"DROP TRIGGER IF EXISTS {name}"))
                    conn.execute(text(ddl))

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
