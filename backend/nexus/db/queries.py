"""Read-only query conditions shared by packages that must not import each other."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import ColumnElement

from nexus.db.models import Approval


def approval_waiting(now: datetime | None = None) -> tuple[ColumnElement[bool], ...]:
    """A request a person can still answer: stored as pending and not yet overdue."""
    return (Approval.status == "pending", Approval.expires_at >= (now or datetime.now(UTC)))
