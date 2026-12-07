"""Read-only view of the hash-chained audit log (`nexus audit-log`).

Entries were redacted before they were hashed and stored (nexus.audit.append), so they can be
shown as they are. Nothing here writes to the log.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from nexus.db.models import AuditLog
from nexus.db.session import Database


def audit_history(db: Database, *, limit: int = 30, action: str | None = None,
                  target: str | None = None, actor: str | None = None) -> list[dict[str, Any]]:
    """Newest entries first. `action` is a prefix (`approval.` matches `approval.decided`);
    `target` and `actor` match a substring, case-insensitively."""
    query = select(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 1000)))
    if action:
        query = query.where(AuditLog.action.startswith(action, autoescape=True))
    if target:
        query = query.where(AuditLog.target.icontains(target, autoescape=True))
    if actor:
        query = query.where(AuditLog.actor.icontains(actor, autoescape=True))
    with db.session() as s:
        return [{"id": e.id, "at": e.created_at, "actor": e.actor, "action": e.action,
                 "target": e.target, "details": e.details} for e in s.scalars(query)]


def render(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "no matching audit entries"
    lines = []
    for r in rows:
        detail = ", ".join(f"{k}={v}" for k, v in list((r["details"] or {}).items())[:4])
        lines.append(f"#{r['id']:<6} {r['at'][:19]}  {r['actor'][:12]:<12} {r['action'][:28]:<28} "
                     f"{(r['target'] or '-')[:40]:<40} {detail[:80]}")
    return "\n".join(lines)
