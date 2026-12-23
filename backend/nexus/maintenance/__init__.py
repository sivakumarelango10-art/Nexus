"""NEXUS looking after itself: its own crashes and what it can prepare for them
(docs/SELF_CARE.md)."""

from nexus.maintenance.service import Maintenance, MaintenanceError

__all__ = ["Maintenance", "MaintenanceError"]
