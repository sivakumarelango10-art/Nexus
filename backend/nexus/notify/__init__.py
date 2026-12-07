"""Failure notifications: see nexus.notify.service and docs/NOTIFICATIONS.md."""

from nexus.notify.service import (
    RANK,
    Category,
    DeliveryError,
    Event,
    Severity,
    acknowledge,
    cleanup,
    deliver_pending,
    notify,
    summary,
)

__all__ = ["RANK", "Category", "DeliveryError", "Event", "Severity", "acknowledge", "cleanup",
           "deliver_pending", "notify", "summary"]
