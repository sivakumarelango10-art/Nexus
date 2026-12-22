"""What NEXUS does for itself after the nightly cycle. Never raises, never acts under STOP."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from nexus.config import Settings
from nexus.db.session import Database
from nexus.maintenance.service import Maintenance, MaintenanceError
from nexus.notify.service import Category, Event, Severity, notify
from nexus.updater import UpdateError, Updater

log = logging.getLogger(__name__)


async def look_after_self(settings: Settings, db: Database, *, updater: Updater | None = None,
                          maintenance: Maintenance | None = None,
                          client_factory: Callable[[Settings], Any] | None = None
                          ) -> dict[str, Any]:
    if settings.stop_file.exists():
        return {"skipped": "emergency stop"}
    out: dict[str, Any] = {}
    if settings.self_repair != "off":
        try:
            out["problems"] = _problems(settings, db, maintenance or Maintenance(settings, db))
        except Exception as exc:  # noqa: BLE001 - housekeeping never fails the cycle
            log.exception("reading NEXUS's own problems failed")
            out["problems"] = {"error": exc.__class__.__name__}
    if settings.self_update != "off":
        try:
            out["update"] = await _update(settings, db, updater or Updater(
                settings, db, client_factory=client_factory))
        except UpdateError as exc:
            out["update"] = {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - housekeeping never fails the cycle
            log.exception("checking for a NEXUS update failed")
            out["update"] = {"error": exc.__class__.__name__}
    return out


def _problems(settings: Settings, db: Database, own: Maintenance) -> dict[str, Any]:
    new = own.collect()
    out: dict[str, Any] = {"new": len(new)}
    open_now = [p for p in own.overview()["problems"] if p["state"] == "open"]
    if new:
        first = next((p for p in open_now if p["id"] in new), None)
        what = f"{first['exception']} in {first['function']}" if first else "see the page"
        notify(db, settings, Event(
            Category.SELF_PROBLEM, Severity.WARNING,
            f"NEXUS found {len(new)} new problem{'' if len(new) == 1 else 's'} in itself",
            f"{what}. Open “Updates & self-repair” to look at it.",
            source="maintenance", dedupe_key=f"self-problem:{max(new)}"))
    if settings.self_repair == "prepare":
        # One a night, the most frequent first; each one still waits for the owner's approval.
        todo = sorted((p for p in open_now if not p["protected"]),
                      key=lambda p: -p["occurrences"])
        if todo and (blocked := own.blocked()):
            out["not_prepared"] = blocked
        elif todo:
            try:
                out["preparing"] = own.prepare_fix(todo[0]["id"], requested_by="maintenance")
            except MaintenanceError as exc:
                out["not_prepared"] = str(exc)
    return out


async def _update(settings: Settings, db: Database, updater: Updater) -> dict[str, Any]:
    updater.settle()
    seen = await updater.check()
    out: dict[str, Any] = {"state": seen["state"]}
    if seen["state"] != "ready":
        return out
    sha = seen["latest"]["sha"]
    if settings.self_update == "install" and not updater.tried(sha):
        out["update_id"] = updater.start(sha, requested_by="maintenance")
        return out
    notify(db, settings, Event(
        Category.SELF_UPDATE, Severity.INFO, "A newer NEXUS is ready",
        f"{seen['latest']['title']}. Open “Updates & self-repair” to install it.",
        source="updater", dedupe_key=f"self-update-ready:{sha}", dedupe_minutes=7 * 24 * 60))
    return out
