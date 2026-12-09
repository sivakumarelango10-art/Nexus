"""Indian Standard Time (IST) for scheduling and for every time shown to the owner.

IST is UTC+05:30 all year (India has no daylight saving), so a fixed offset is exact and does
not depend on the PC's time-zone setting or on the tz database (Windows Python ships without
one). Storage stays in UTC; IST is used to compute the daily slot and to format times.
Times are shown in 12-hour form with AM/PM, for example "9 Dec 2026, 2:00 AM IST".
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")

_CLOCK = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])?\s*$")


def now_ist() -> datetime:
    return datetime.now(UTC).astimezone(IST)


def to_ist(value: datetime) -> datetime:
    """A datetime in IST. Naive values are UTC (that is how the database stores them)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(IST)


def parse_clock(text: str) -> time:
    """Parse a time of day: "02:00", "2:00 AM", "2 AM" or "14:30". Raises ValueError."""
    match = _CLOCK.match(text or "")
    if not match:
        raise ValueError(f"not a time of day: {text!r}")
    hour, minute, meridiem = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            raise ValueError(f"hour must be 1-12 with AM/PM: {text!r}")
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"not a time of day: {text!r}")
    return time(hour, minute)


def fmt_clock(value: datetime | time) -> str:
    """12-hour clock time, e.g. "2:00 AM" (IST for datetimes)."""
    t = to_ist(value).time() if isinstance(value, datetime) else value
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def fmt_ist(value: datetime, *, date: bool = True) -> str:
    """Owner-facing IST time, e.g. "9 Dec 2026, 2:00 AM IST" or "2:00 AM IST"."""
    local = to_ist(value)
    clock = fmt_clock(local)
    if not date:
        return f"{clock} IST"
    return f"{local.day} {local:%b %Y}, {clock} IST"
