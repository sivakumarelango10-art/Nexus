"""Hash-chained, append-only audit log.

Security-critical: self-improvement patches may not modify this package (SECURITY_MODEL §7).
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from nexus.db.models import AuditLog
from nexus.redaction import redact, redact_obj

GENESIS = "0" * 64
_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
_LOCK_KEY = "_nexus_audit_locks"


def _db_lock_key(session: Session) -> str:
    bind = session.get_bind()
    url = getattr(bind, "url", None)
    if url is not None:
        raw = url.render_as_string(hide_password=True)
        if ":memory:" not in raw:
            return raw
    return f"engine:{id(getattr(bind, 'engine', bind))}"


def _is_sqlite_file_db(session: Session) -> bool:
    """True for pooled file-backed SQLite DBs where BEGIN IMMEDIATE serializes all writers."""
    bind = session.get_bind()
    if bind.dialect.name != "sqlite":
        return False
    engine = getattr(bind, "engine", bind)
    if isinstance(getattr(engine, "pool", None), StaticPool):
        return False
    url = getattr(engine, "url", None)
    if url is None:
        return False
    return ":memory:" not in url.render_as_string(hide_password=True)


def _acquire_session_lock(session: Session) -> None:
    key = _db_lock_key(session)
    held: set[str] = session.info.setdefault(_LOCK_KEY, set())
    if key in held:
        return
    with _LOCKS_GUARD:
        lock = _DB_LOCKS.setdefault(key, threading.RLock())
    lock.acquire()
    held.add(key)

    if session.info.get("_nexus_audit_listener"):
        return
    session.info["_nexus_audit_listener"] = True

    def _release(sess: Session, trans: Any) -> None:
        if trans is not None and getattr(trans, "parent", None) is not None:
            return
        keys: set[str] = sess.info.get(_LOCK_KEY) or set()
        for k in list(keys):
            with _LOCKS_GUARD:
                lk = _DB_LOCKS.get(k)
            if lk is not None:
                lk.release()
            keys.discard(k)

    event.listen(session, "after_transaction_end", _release)


def _acquire_sqlite_immediate_lock(session: Session) -> bool:
    """Acquire SQLite's RESERVED write lock before reading the chain tip.

    Checks the DBAPI connection's `in_transaction` flag rather than SQLAlchemy's
    `session.in_transaction()`, because legacy pysqlite does not start a SQLite
    transaction on SELECT (so ORM `in_transaction()` is already True while no
    DBAPI transaction or write lock exists). Uses `no_autoflush` so pending dirty
    ORM mutations do not flush first and trigger `cannot start a transaction
    within a transaction`.
    """
    with session.no_autoflush:
        conn = session.connection()
        raw_conn = getattr(conn.connection, "driver_connection", None)
        in_tx = getattr(raw_conn, "in_transaction", None)
        if not isinstance(in_tx, bool):
            return False
        if not in_tx:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    return True


def _digest(prev_hash: str, created_at: str, actor: str, action: str, target: str | None,
            details: dict[str, Any]) -> str:
    body = json.dumps(
        {"at": created_at, "actor": actor, "action": action, "target": target, "details": details},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


def append(session: Session, actor: str, action: str, target: str | None = None,
           details: dict[str, Any] | None = None) -> AuditLog:
    """Append one entry. Details are redacted *before* hashing and storage.

    For file-backed SQLite databases, acquires the SQLite RESERVED write lock via
    `BEGIN IMMEDIATE` (checking DBAPI `in_transaction`, not ORM autobegin state)
    before reading `prev_hash`, keeping the audit row atomic with the caller's
    enclosing transaction and avoiding in-process lock-ordering deadlocks. For
    `:memory:` / `StaticPool` SQLite and other backends, holds a per-database
    `RLock` until the enclosing root transaction ends.
    """
    clean: dict[str, Any] = redact_obj(details or {})
    # Round-trip through JSON so what we hash is exactly what the JSON column stores.
    clean = json.loads(json.dumps(clean, default=str))
    target = redact(target) if target else target
    if not (_is_sqlite_file_db(session) and _acquire_sqlite_immediate_lock(session)):
        _acquire_session_lock(session)
        if session.get_bind().dialect.name == "sqlite":
            _acquire_sqlite_immediate_lock(session)
    last = session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(1)).first()
    prev_hash = last.hash if last else GENESIS
    created_at = datetime.now(UTC).isoformat()
    entry = AuditLog(
        created_at=created_at,
        actor=actor,
        action=action,
        target=target,
        details=clean,
        prev_hash=prev_hash,
        hash=_digest(prev_hash, created_at, actor, action, target, clean),
    )
    session.add(entry)
    session.flush()
    return entry


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    entries: int
    first_bad_id: int | None = None
    reason: str | None = None


def verify(session: Session) -> VerifyResult:
    prev = GENESIS
    count = 0
    for entry in session.scalars(select(AuditLog).order_by(AuditLog.id)):
        count += 1
        if entry.prev_hash != prev:
            return VerifyResult(False, count, entry.id, "prev_hash does not match previous entry")
        expected = _digest(prev, entry.created_at, entry.actor, entry.action, entry.target,
                           entry.details)
        if expected != entry.hash:
            return VerifyResult(False, count, entry.id, "content hash mismatch")
        prev = entry.hash
    return VerifyResult(True, count)
