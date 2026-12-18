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
                "(NEW.status NOT IN ('pending', 'approved', 'executing', 'executed', "
                "'rejected', 'expired', 'failed', 'uncertain')) OR "
                "(OLD.status IN ('executed', 'rejected', 'expired', 'failed') "
                "AND (NEW.status IS NOT OLD.status OR NEW.executed_at IS NOT OLD.executed_at "
                "OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.decided_by IS NOT OLD.decided_by "
                "OR NEW.decided_at IS NOT OLD.decided_at)) OR "
                "(OLD.status = 'uncertain' "
                "AND (NEW.status NOT IN ('uncertain', 'executed', 'failed') "
                "OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.decided_by IS NOT OLD.decided_by "
                "OR NEW.decided_at IS NOT OLD.decided_at "
                "OR (NEW.status IN ('executed', 'failed') AND NEW.executed_at IS NULL))) OR "
                "(OLD.status = 'pending' AND ("
                "NEW.status NOT IN ('pending', 'approved', 'rejected', 'expired') OR "
                "(NEW.status IN ('approved', 'rejected') AND ("
                "NEW.decided_by IS NULL "
                "OR length(trim(NEW.decided_by, ' ' || char(9) || char(10) || char(13))) = 0 "
                "OR datetime(NEW.decided_at) IS NULL OR NEW.claimed_at IS NOT NULL "
                "OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'expired' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'pending' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL "
                "OR NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL))"
                ")) OR "
                "(OLD.status = 'approved' AND ("
                "NEW.status NOT IN ('approved', 'executing', 'failed', 'expired') OR "
                "(NEW.status = 'executing' AND ("
                "OLD.decided_by IS NULL "
                "OR length(trim(OLD.decided_by, ' ' || char(9) || char(10) || char(13))) = 0 "
                "OR datetime(OLD.decided_at) IS NULL OR NEW.claimed_at IS NULL "
                "OR NEW.executed_at IS NOT NULL OR datetime(OLD.expires_at) IS NULL "
                "OR datetime(OLD.expires_at) < datetime('now'))) OR "
                "(NEW.status = 'failed' AND ("
                "OLD.decided_by IS NULL "
                "OR length(trim(OLD.decided_by, ' ' || char(9) || char(10) || char(13))) = 0 "
                "OR datetime(OLD.decided_at) IS NULL OR NEW.executed_at IS NULL "
                "OR NEW.error IS NULL "
                "OR length(trim(NEW.error, ' ' || char(9) || char(10) || char(13))) = 0)) OR "
                "(NEW.status = 'expired' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'approved' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL))"
                ")) OR "
                "(OLD.status = 'executing' AND ("
                "NEW.status NOT IN ("
                "'executing', 'executed', 'failed', 'uncertain', 'expired', 'approved') OR "
                "(NEW.status = 'executing' AND ("
                "OLD.claimed_at IS NULL OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status IN ('executed', 'failed') AND ("
                "NEW.claimed_at IS NOT OLD.claimed_at OR NEW.executed_at IS NULL)) OR "
                "(NEW.status = 'uncertain' AND ("
                "OLD.claimed_at IS NULL OR NEW.claimed_at IS NOT OLD.claimed_at)) OR "
                "(NEW.status = 'expired' AND ("
                "(datetime(OLD.expires_at) IS NOT NULL "
                "AND datetime(OLD.expires_at) >= datetime('now')) "
                "OR NEW.claimed_at IS NOT OLD.claimed_at OR NEW.executed_at IS NOT NULL "
                "OR EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id "
                "AND oi.status IN ('succeeded', 'uncertain', 'reconciliation_required')))) OR "
                "(NEW.status = 'approved' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL OR "
                "datetime(OLD.expires_at) IS NULL OR "
                "datetime(OLD.expires_at) < datetime('now') OR "
                "EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id AND oi.status != 'failed') OR "
                "NOT EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id AND oi.status = 'failed' "
                "AND oi.kind = OLD.kind AND oi.repository = OLD.repository "
                "AND oi.branch IS OLD.branch AND oi.commit_sha IS OLD.commit_sha "
                "AND oi.parent_sha IS OLD.parent_sha AND oi.base_sha IS OLD.base_sha "
                "AND oi.diff_hash IS OLD.diff_hash "
                "AND LOWER(COALESCE(oi.error, '')) LIKE 'rate_limited:%')"
                ")))) OR "
                "(datetime(NEW.expires_at) IS NULL OR "
                "datetime(NEW.expires_at) > datetime(OLD.expires_at) OR "
                "(datetime(NEW.expires_at) = datetime(OLD.expires_at) AND "
                "NEW.expires_at > OLD.expires_at)) OR "
                "((OLD.decided_by IS NOT NULL OR OLD.decided_at IS NOT NULL) AND ("
                "NEW.decided_by IS NOT OLD.decided_by OR NEW.decided_at IS NOT OLD.decided_at))"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'invalid approval lifecycle transition'); "
                "END",
            ),
            (
                "trg_approvals_no_delete",
                "CREATE TRIGGER trg_approvals_no_delete "
                "BEFORE DELETE ON approvals "
                "BEGIN "
                "SELECT RAISE(ABORT, 'approval history cannot be deleted'); "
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
        except BaseException:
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
