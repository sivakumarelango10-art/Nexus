"""Engine/session management. SQLite runs in WAL mode with foreign keys enforced."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, make_url, text
from sqlalchemy.orm import Session, sessionmaker

from nexus.db.models import Base
from nexus.db.validators import (
    sql_nonempty_text_expr,
    sql_valid_actor_expr,
    sql_valid_timestamp_expr,
)


def _sqlite_path(url: str) -> Path | None:
    """The database file, or None. Parsed by SQLAlchemy: a rendered URL escapes "C:" as "C%3A",
    and reading it as plain text made a folder of that name in the working directory."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or parsed.database in (None, "", ":memory:"):
        return None
    return Path(str(parsed.database))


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
        val_decided_by_new = sql_valid_actor_expr("NEW.decided_by")
        val_decided_by_old = sql_valid_actor_expr("OLD.decided_by")
        val_decided_at_new = sql_valid_timestamp_expr("NEW.decided_at")
        val_decided_at_old = sql_valid_timestamp_expr("OLD.decided_at")
        val_expires_at_new = sql_valid_timestamp_expr("NEW.expires_at")
        val_expires_at_old = sql_valid_timestamp_expr("OLD.expires_at")
        val_claimed_at_new = sql_valid_timestamp_expr("NEW.claimed_at")
        val_claimed_at_old = sql_valid_timestamp_expr("OLD.claimed_at")
        val_executed_at_new = sql_valid_timestamp_expr("NEW.executed_at")
        val_reason_new = sql_nonempty_text_expr("NEW.reason")
        val_reason_old = sql_nonempty_text_expr("OLD.reason")
        val_error_new = sql_nonempty_text_expr("NEW.error")
        val_op_id_new = sql_valid_actor_expr("NEW.operation_id")
        val_repo_new = sql_valid_actor_expr("NEW.repository")

        superseded_rl_sql = (
            "(oi.status = 'failed' "
            "AND LOWER(COALESCE(oi.error, '')) LIKE 'rate_limited:%' "
            "AND EXISTS (SELECT 1 FROM operation_intents oi2 "
            "WHERE oi2.approval_id = OLD.id AND oi2.id > oi.id "
            "AND oi2.status = 'succeeded'))"
        )
        conflicting_exec_sibling_sql = (
            "oi.status IN ('pending', 'uncertain', 'reconciliation_required') "  # noqa: S608
            f"OR (oi.status = 'failed' AND NOT {superseded_rl_sql}) "
            "OR (oi.status = 'executing' AND EXISTS ("
            "SELECT 1 FROM operation_intents oi2 "
            "WHERE oi2.approval_id = OLD.id AND oi2.id != oi.id "
            "AND oi2.status IN ('executing', 'succeeded')))"
        )
        conflicting_uncertain_sibling_sql = (
            "oi.status IN ('pending', 'executing', 'uncertain', 'reconciliation_required') "
            f"OR (oi.status = 'failed' AND NOT {superseded_rl_sql})"
        )

        triggers: tuple[tuple[str, str], ...] = (
            (
                "trg_approvals_insert_guard",
                "CREATE TRIGGER trg_approvals_insert_guard "
                "BEFORE INSERT ON approvals "
                "WHEN ("
                "NEW.kind NOT IN ('branch_push', 'open_pr', 'merge', 'create_repo') OR "
                "NEW.status NOT IN ('pending', 'approved', 'executing', 'executed', "
                "'rejected', 'expired', 'failed', 'uncertain') OR "
                f"NOT {val_expires_at_new} OR "
                "(NEW.status = 'pending' AND ("
                "NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL "
                "OR NEW.reason IS NOT NULL "
                "OR NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status IN ('approved', 'rejected') AND ("
                f"NOT {val_decided_by_new} OR NOT {val_decided_at_new} "
                f"OR NOT {val_reason_new} "
                "OR NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'executing' AND ("
                f"NOT {val_decided_by_new} OR NOT {val_decided_at_new} "
                f"OR NOT {val_reason_new} "
                f"OR NOT {val_claimed_at_new} OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status IN ('executed', 'failed', 'uncertain') AND ("
                f"NOT {val_decided_by_new} OR NOT {val_decided_at_new} "
                f"OR NOT {val_reason_new} "
                f"OR NOT {val_executed_at_new})) OR "
                f"(NEW.status = 'failed' AND NOT {val_error_new})"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'invalid approval initial state'); "
                "END",
            ),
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
                "CREATE TRIGGER trg_approvals_immutable_lifecycle "  # noqa: S608
                "BEFORE UPDATE ON approvals "
                "WHEN ("
                "(NEW.status NOT IN ('pending', 'approved', 'executing', 'executed', "
                "'rejected', 'expired', 'failed', 'uncertain')) OR "
                "(OLD.status IN ('executed', 'rejected', 'expired', 'failed') "
                "AND (NEW.status IS NOT OLD.status OR NEW.executed_at IS NOT OLD.executed_at "
                "OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.decided_by IS NOT OLD.decided_by "
                "OR NEW.decided_at IS NOT OLD.decided_at "
                "OR NEW.reason IS NOT OLD.reason)) OR "
                "(OLD.status = 'uncertain' "
                "AND (NEW.status NOT IN ('uncertain', 'executed', 'failed') "
                "OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.decided_by IS NOT OLD.decided_by "
                "OR NEW.decided_at IS NOT OLD.decided_at "
                "OR NEW.reason IS NOT OLD.reason "
                f"OR (NEW.status = 'failed' AND (NOT {val_executed_at_new} "
                f"OR NOT {val_error_new})) "
                f"OR (NEW.status = 'executed' AND (NOT {val_executed_at_new} "
                "OR (EXISTS (SELECT 1 FROM operation_intents oi WHERE oi.approval_id = OLD.id) "
                "AND (EXISTS (SELECT 1 FROM operation_intents oi WHERE oi.approval_id = OLD.id "
                f"AND ({conflicting_uncertain_sibling_sql})) "
                "OR NOT EXISTS (SELECT 1 FROM operation_intents oi WHERE oi.approval_id = OLD.id "
                "AND oi.status = 'succeeded'))))))) OR "
                "(OLD.status = 'pending' AND ("
                "NEW.status NOT IN ('pending', 'approved', 'rejected', 'expired') OR "
                "OLD.claimed_at IS NOT NULL OR OLD.executed_at IS NOT NULL OR "
                "(NEW.status IN ('approved', 'rejected') AND ("
                f"NOT {val_decided_by_new} OR NOT {val_decided_at_new} "
                f"OR NOT {val_reason_new} "
                "OR NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'expired' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL "
                "OR NEW.reason IS NOT NULL)) OR "
                "(NEW.status = 'pending' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL "
                "OR NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL "
                "OR NEW.reason IS NOT NULL))"
                ")) OR "
                "(OLD.status = 'approved' AND ("
                "NEW.status NOT IN ('approved', 'executing', 'failed', 'expired') OR "
                "(NEW.status = 'executing' AND ("
                f"NOT {val_decided_by_old} OR NOT {val_decided_at_old} "
                f"OR NOT {val_reason_old} "
                f"OR NOT {val_claimed_at_new} OR NEW.executed_at IS NOT NULL "
                f"OR NOT {val_expires_at_old} OR datetime(OLD.expires_at) < datetime('now') "
                "OR EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id AND oi.status IN "
                "('pending', 'succeeded', 'uncertain', 'reconciliation_required')))) OR "
                "(NEW.status = 'failed' AND ("
                f"NOT {val_decided_by_old} OR NOT {val_decided_at_old} "
                f"OR NOT {val_executed_at_new} OR NOT {val_error_new})) OR "
                "(NEW.status = 'expired' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'approved' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL))"
                ")) OR "
                "(OLD.status = 'executing' AND ("
                "NEW.status NOT IN ("
                "'executing', 'executed', 'failed', 'uncertain', 'expired', 'approved') OR "
                f"NOT {val_decided_by_old} OR NOT {val_decided_at_old} OR "
                "(NEW.status = 'executing' AND ("
                f"NOT {val_claimed_at_old} OR NEW.claimed_at IS NOT OLD.claimed_at "
                "OR NEW.executed_at IS NOT NULL)) OR "
                "(NEW.status = 'executed' AND ("
                f"NOT {val_claimed_at_old} OR NEW.claimed_at IS NOT OLD.claimed_at "
                f"OR NOT {val_executed_at_new} "
                "OR EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id "
                f"AND ({conflicting_exec_sibling_sql})) "
                "OR (EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id) "
                "AND NOT EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id "
                "AND oi.status IN ('executing', 'succeeded'))))) OR "
                "(NEW.status = 'failed' AND ("
                f"NOT {val_claimed_at_old} OR NEW.claimed_at IS NOT OLD.claimed_at "
                f"OR NOT {val_executed_at_new} OR NOT {val_error_new} "
                "OR EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id AND oi.status = 'succeeded'))) OR "
                "(NEW.status = 'uncertain' AND ("
                f"NOT {val_claimed_at_old} OR NEW.claimed_at IS NOT OLD.claimed_at "
                f"OR (NEW.executed_at IS NOT NULL AND NOT {val_executed_at_new}))) OR "
                "(NEW.status = 'expired' AND ("
                f"NOT {val_claimed_at_old} OR "
                f"({val_expires_at_old} AND datetime(OLD.expires_at) >= datetime('now')) "
                "OR NEW.claimed_at IS NOT OLD.claimed_at OR NEW.executed_at IS NOT NULL "
                "OR EXISTS (SELECT 1 FROM operation_intents oi "
                "WHERE oi.approval_id = OLD.id "
                "AND oi.status IN ('succeeded', 'uncertain', 'reconciliation_required')))) OR "
                "(NEW.status = 'approved' AND ("
                "NEW.claimed_at IS NOT NULL OR NEW.executed_at IS NOT NULL OR "
                f"NOT {val_expires_at_old} OR "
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
                f"(NOT {val_expires_at_new} OR "
                "datetime(NEW.expires_at) > datetime(OLD.expires_at) OR "
                "(datetime(NEW.expires_at) = datetime(OLD.expires_at) AND "
                "NEW.expires_at > OLD.expires_at)) OR "
                "((OLD.decided_by IS NOT NULL OR OLD.decided_at IS NOT NULL "
                "OR OLD.reason IS NOT NULL) AND ("
                "NEW.decided_by IS NOT OLD.decided_by OR NEW.decided_at IS NOT OLD.decided_at "
                "OR NEW.reason IS NOT OLD.reason))"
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
            (
                "trg_operation_intents_insert_guard",
                "CREATE TRIGGER trg_operation_intents_insert_guard "  # noqa: S608
                "BEFORE INSERT ON operation_intents "
                "WHEN ("
                "NEW.kind NOT IN ('branch_push', 'open_pr', 'merge', 'create_repo') OR "
                "NEW.status NOT IN ('pending', 'executing', 'succeeded', 'failed', "
                "'uncertain', 'reconciliation_required') OR "
                f"NOT {val_op_id_new} OR NOT {val_repo_new} OR "
                "(NEW.approval_id IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM approvals a WHERE a.id = NEW.approval_id "
                "AND a.kind = NEW.kind "
                "AND LOWER(a.repository) = LOWER(NEW.repository) "
                "AND (NEW.kind = 'create_repo' OR ("
                "a.subject_id IS NEW.job_id "
                "AND a.branch IS NEW.branch "
                "AND a.commit_sha IS NEW.commit_sha "
                "AND a.parent_sha IS NEW.parent_sha "
                "AND a.base_sha IS NEW.base_sha "
                "AND a.diff_hash IS NEW.diff_hash)))) OR "
                "(NEW.approval_id IS NOT NULL AND NEW.status IN ('pending', 'executing') "
                "AND NOT EXISTS ("
                "SELECT 1 FROM approvals a WHERE a.id = NEW.approval_id "
                "AND a.status IN ('approved', 'executing')))"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'invalid operation intent association'); "
                "END",
            ),
            (
                "trg_operation_intents_immutable_bindings",
                "CREATE TRIGGER trg_operation_intents_immutable_bindings "
                "BEFORE UPDATE ON operation_intents "
                "WHEN ("
                "NEW.operation_id IS NOT OLD.operation_id OR "
                "NEW.kind IS NOT OLD.kind OR "
                "NEW.repository IS NOT OLD.repository OR "
                "(OLD.approval_id IS NOT NULL AND NEW.approval_id IS NOT OLD.approval_id) OR "
                "(OLD.job_id IS NOT NULL AND NEW.job_id IS NOT OLD.job_id) OR "
                "(OLD.branch IS NOT NULL AND NEW.branch IS NOT OLD.branch) OR "
                "(OLD.base_sha IS NOT NULL AND NEW.base_sha IS NOT OLD.base_sha) OR "
                "(OLD.parent_sha IS NOT NULL AND NEW.parent_sha IS NOT OLD.parent_sha) OR "
                "(OLD.diff_hash IS NOT NULL AND NEW.diff_hash IS NOT OLD.diff_hash) OR "
                "(OLD.commit_sha IS NOT NULL AND NEW.commit_sha IS NOT OLD.commit_sha) OR "
                "NEW.status NOT IN ('pending', 'executing', 'succeeded', 'failed', "
                "'uncertain', 'reconciliation_required')"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'operation intent bindings are immutable'); "
                "END",
            ),
            (
                "trg_audit_logs_chain_guard",
                "CREATE TRIGGER trg_audit_logs_chain_guard "
                "BEFORE INSERT ON audit_logs "
                "WHEN NEW.prev_hash != COALESCE("
                "(SELECT hash FROM audit_logs ORDER BY id DESC LIMIT 1), "
                "'0000000000000000000000000000000000000000000000000000000000000000'"
                ") BEGIN "
                "SELECT RAISE(ABORT, 'audit chain prev_hash mismatch'); "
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
