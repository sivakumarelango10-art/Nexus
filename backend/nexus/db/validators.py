"""Shared Python and SQLite validation rules for approval timestamps and metadata."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

CANONICAL_TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,6}))?"
    r"(?:(Z)|([+-])(\d{2}):(\d{2}))?$"
)

# Complete Unicode str.isspace() + Z* separator set (ASCII controls + C1 NEL + Zs/Zl/Zp).
UNICODE_WHITESPACE_CODEPOINTS: tuple[int, ...] = (
    9, 10, 11, 12, 13, 28, 29, 30, 31, 32,
    133, 160, 5760,
    8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201, 8202,
    8232, 8233, 8239, 8287, 12288,
)
UNICODE_WHITESPACE_STR = "".join(chr(cp) for cp in UNICODE_WHITESPACE_CODEPOINTS)
SQL_WHITESPACE_CHARS = " || ".join(f"char({cp})" for cp in UNICODE_WHITESPACE_CODEPOINTS)
_DISALLOWED_UNICODE_SPACE = frozenset(
    chr(cp) for cp in UNICODE_WHITESPACE_CODEPOINTS if cp >= 0x80
)
_SQL_UNICODE_SPACE_EXPR = " || ".join(
    f"char({cp})" for cp in UNICODE_WHITESPACE_CODEPOINTS if cp >= 0x80
)


def parse_canonical_timestamp(value: object) -> datetime | None:
    """Parse strictly canonical ISO-8601 / SQLite UTC timestamps; reject relative date words."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    m = CANONICAL_TIMESTAMP_RE.fullmatch(value)
    if m is None:
        return None
    year_s, month_s, day_s, hour_s, minute_s, second_s, frac_s, z_flag, sign, tzh_s, tzm_s = (
        m.groups()
    )
    if year_s == "0000":
        return None
    micro = int((frac_s or "").ljust(6, "0"))
    try:
        dt = datetime(
            int(year_s), int(month_s), int(day_s),
            int(hour_s), int(minute_s), int(second_s), micro,
        )
    except ValueError:
        return None
    if z_flag == "Z":
        return dt.replace(tzinfo=UTC)
    if sign is not None and tzh_s is not None and tzm_s is not None:
        tzh, tzm = int(tzh_s), int(tzm_s)
        if not (0 <= tzh <= 23 and 0 <= tzm <= 59):
            return None
        delta = timedelta(hours=tzh, minutes=tzm)
        return dt.replace(tzinfo=timezone(-delta if sign == "-" else delta)).astimezone(UTC)
    return dt.replace(tzinfo=UTC)


def is_valid_canonical_timestamp(value: object) -> bool:
    return parse_canonical_timestamp(value) is not None


def _has_forbidden_unicode_space(text: str) -> bool:
    return any(ch in _DISALLOWED_UNICODE_SPACE for ch in text)


def is_valid_actor_identifier(value: object) -> bool:
    """Actor identifier must be non-empty, untrimmed-clean, and free of control whitespace."""
    if not isinstance(value, str):
        return False
    if not value or value != value.strip() or _has_forbidden_unicode_space(value):
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def is_nonempty_text(value: object) -> bool:
    """Free-form error/reason text must not be empty, whitespace-only, or carry NUL/VT/FF/DEL."""
    if not isinstance(value, str):
        return False
    if not value.strip():
        return False
    return not any(ord(ch) in (0, 11, 12, 127) for ch in value)


def sql_valid_timestamp_expr(col: str) -> str:
    """Return a pure-SQLite expression matching ``parse_canonical_timestamp`` semantics."""
    base = f"(substr({col}, 1, 10) || ' ' || substr({col}, 12, 8))"
    valid_tz_at_end = (
        f"(substr({col}, length({col}) - 5, 6) GLOB '[+-][0-9][0-9]:[0-9][0-9]' "
        f"AND substr({col}, length({col}) - 4, 2) <= '23' "
        f"AND substr({col}, length({col}) - 1, 2) <= '59')"
    )
    tail_ok = (
        f"(length({col}) = 19 OR "
        f"substr({col}, 20) = 'Z' OR "
        f"(length({col}) = 25 AND {valid_tz_at_end}) OR "
        f"(length({col}) BETWEEN 21 AND 26 AND substr({col}, 20, 1) = '.' "
        f"AND trim(substr({col}, 21), '0123456789') = '') OR "
        f"(length({col}) BETWEEN 22 AND 27 AND substr({col}, 20, 1) = '.' "
        f"AND substr({col}, length({col}), 1) = 'Z' "
        f"AND trim(substr({col}, 21, length({col}) - 21), '0123456789') = '') OR "
        f"(length({col}) BETWEEN 27 AND 32 AND substr({col}, 20, 1) = '.' "
        f"AND {valid_tz_at_end} "
        f"AND trim(substr({col}, 21, length({col}) - 26), '0123456789') = ''))"
    )
    return (
        f"(typeof({col}) = 'text' AND length({col}) BETWEEN 19 AND 32 "
        f"AND substr({col}, 1, 19) GLOB "
        "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][ T][0-9][0-9]:[0-9][0-9]:[0-9][0-9]' "
        f"AND substr({col}, 1, 4) >= '0001' "
        f"AND substr({col}, 12, 2) <= '23' "
        f"AND substr({col}, 15, 2) <= '59' "
        f"AND substr({col}, 18, 2) <= '59' "
        f"AND (datetime({base}) IS {base}) "
        f"AND datetime({col}) IS NOT NULL "
        f"AND {tail_ok})"
    )


def sql_valid_actor_expr(col: str) -> str:
    """Reject NULL, empty, untrimmed/whitespace-only, NUL, DEL, C0 controls, and Unicode space."""
    has_ctrl = (
        f"({col} GLOB '*[' || char(1) || '-' || char(31) || char(127) || "
        f"{_SQL_UNICODE_SPACE_EXPR} || ']*' OR instr({col}, char(0)) > 0)"
    )
    return (
        f"(typeof({col}) = 'text' "
        f"AND length({col}) > 0 "
        f"AND {col} = trim({col}, {SQL_WHITESPACE_CHARS}) "
        f"AND NOT {has_ctrl})"
    )


def sql_nonempty_text_expr(col: str) -> str:
    """Reject NULL, empty, whitespace-only (ASCII + Unicode separators), and NUL/VT/FF/DEL."""
    has_bad_ctrl = (
        f"({col} GLOB '*[' || char(11) || char(12) || char(127) || ']*' "
        f"OR instr({col}, char(0)) > 0)"
    )
    return (
        f"(typeof({col}) = 'text' "
        f"AND length(trim({col}, {SQL_WHITESPACE_CHARS})) > 0 "
        f"AND NOT {has_bad_ctrl})"
    )
