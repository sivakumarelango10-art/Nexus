"""Read-only query conditions shared by packages that must not import each other."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from nexus.db.models import Approval, SelfUpdate


def approval_waiting(now: datetime | None = None) -> tuple[ColumnElement[bool], ...]:
    """A request a person can still answer: stored as pending and not yet overdue."""
    return (Approval.status == "pending", Approval.expires_at >= (now or datetime.now(UTC)))


def update_switching(s: Session) -> bool:
    """An update of NEXUS is about to stop it: work that runs is finished, none is started."""
    return s.scalars(select(SelfUpdate.id).where(
        SelfUpdate.status == "switching").limit(1)).first() is not None
