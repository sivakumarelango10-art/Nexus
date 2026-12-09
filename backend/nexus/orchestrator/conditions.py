"""Conditions checked before an automatic catch-up cycle starts: power and internet.

A catch-up never starts on a low battery or without a connection; it waits and the next check
(every few minutes while the API runs, hourly and on wake from the scheduled task) tries again.
Both probes are read-only: power comes from GetSystemPowerStatus, the internet probe opens and
closes one TCP connection to the GitHub API host (NEXUS already talks to it), sending nothing.
"""

from __future__ import annotations

import socket
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

from nexus.config import Settings


@dataclass(frozen=True)
class Power:
    on_mains: bool | None  # None: unknown (no battery information)
    battery_percent: int | None  # None: no battery or unknown


@dataclass(frozen=True)
class Conditions:
    power: Power
    online: bool
    blocked_reason: str | None  # "on_battery" | "offline" | None

    def to_dict(self) -> dict[str, object]:
        return {"on_mains": self.power.on_mains, "battery_percent": self.power.battery_percent,
                "online": self.online, "blocked_reason": self.blocked_reason}


def power_status() -> Power:
    if sys.platform != "win32":
        return Power(None, None)
    import ctypes
    from ctypes import wintypes

    class SystemPowerStatus(ctypes.Structure):
        _fields_ = [("ACLineStatus", wintypes.BYTE), ("BatteryFlag", wintypes.BYTE),
                    ("BatteryLifePercent", wintypes.BYTE), ("SystemStatusFlag", wintypes.BYTE),
                    ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]

    status = SystemPowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return Power(None, None)
    ac = status.ACLineStatus & 0xFF
    percent = status.BatteryLifePercent & 0xFF
    flag = status.BatteryFlag & 0xFF
    return Power(on_mains=None if ac == 255 else ac == 1,
                 battery_percent=None if percent == 255 or flag & 128 else percent)


def internet_available(settings: Settings, timeout_s: float = 5.0) -> bool:
    host = urlparse(settings.github_api_url).hostname or "api.github.com"
    try:
        with socket.create_connection((host, 443), timeout=timeout_s):
            return True
    except OSError:
        return False


def evaluate(settings: Settings, power: Power, online: bool) -> Conditions:
    reason: str | None = None
    on_battery = power.on_mains is False
    if on_battery and (power.battery_percent is None
                       or power.battery_percent < settings.cycle_recover_min_battery):
        reason = "on_battery"
    elif settings.cycle_recover_needs_internet and not online:
        reason = "offline"
    return Conditions(power, online, reason)


def recovery_conditions(settings: Settings) -> Conditions:
    """Probe power and internet now. Never raises."""
    try:
        power = power_status()
    except Exception:  # noqa: BLE001 - unknown power never blocks; it is reported as unknown
        power = Power(None, None)
    online = internet_available(settings) if settings.cycle_recover_needs_internet else True
    return evaluate(settings, power, online)
