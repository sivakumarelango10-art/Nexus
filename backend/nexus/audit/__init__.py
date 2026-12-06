"""Hash-chained, append-only audit log.

Security-critical: self-improvement patches may not modify this package (SECURITY_MODEL §7).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus.db.models import AuditLog
from nexus.redaction import redact, redact_obj

GENESIS = "0" * 64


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
    """Append one entry. Details are redacted *before* hashing and storage."""
    clean: dict[str, Any] = redact_obj(details or {})
    # Round-trip through JSON so what we hash is exactly what the JSON column stores.
    clean = json.loads(json.dumps(clean, default=str))
    target = redact(target) if target else target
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
