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

from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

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


def _begin_immediate_if_needed(session: Session) -> None:
    bind = session.get_bind()
    if bind.dialect.name == "sqlite" and not session.in_transaction():
        session.execute(text("BEGIN IMMEDIATE"))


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

    Holds a per-database lock until the enclosing transaction ends and starts SQLite
    write transactions with `BEGIN IMMEDIATE` when possible so concurrent callers
    cannot read the same `prev_hash`.
    """
    clean: dict[str, Any] = redact_obj(details or {})
    # Round-trip through JSON so what we hash is exactly what the JSON column stores.
    clean = json.loads(json.dumps(clean, default=str))
    target = redact(target) if target else target
    _acquire_session_lock(session)
    _begin_immediate_if_needed(session)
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
