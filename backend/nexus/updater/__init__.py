"""Install a newer NEXUS safely: tested in a separate copy first, rolled back on any failure
(docs/SELF_CARE.md). Never run by chat, by an agent, or while emergency STOP is on."""

from nexus.updater.service import UpdateError, Updater

__all__ = ["UpdateError", "Updater"]
