"""Find crashes of NEXUS's own code in its log and group them.

A crash counts as NEXUS's own when the deepest frame that belongs to this project is in
``backend/nexus``. Crashes that only say "GitHub is down" or "Docker is not running" are
conditions of this PC, not bugs, and are left out.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nexus.core.policy.risk import FileChange, classify_changes

LOG_FILE = "nexus.jsonl"
_FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>\S+)', re.M)
_LAST = re.compile(r"^(?P<type>[A-Za-z_][\w.]*)(?:: (?P<message>.*))?$")
_OWN = re.compile(r"(?:^|/)(backend/nexus/.+\.py)$")
# What the PC, the network or another program did; NEXUS reports these elsewhere.
_CONDITIONS = frozenset({
    "KeyboardInterrupt", "SystemExit", "CancelledError", "ConnectError", "ConnectTimeout",
    "ReadTimeout", "ReadError", "RemoteProtocolError", "PoolTimeout", "TimeoutError",
    "ConnectionError", "ConnectionResetError", "ConnectionRefusedError", "GitHubError",
    "RateLimitExhausted", "CredentialError", "SandboxError", "SandboxUnavailable", "CloneError",
    "PolicyViolation", "ProviderError", "StructuredOutputError", "MemoryError",
})
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The words Python's own error messages are made of.
_PYTHON_SAYS = frozenset(word for line in (
    "NoneType object has no attribute not a an is of for to in with and or by the from but",
    "were was be must got given takes argument arguments positional keyword required missing",
    "unexpected division zero index out range indices integers unsupported operand type types",
    "invalid literal base cannot could unpack non iterable subscriptable callable too many",
    "few values expected at least most sequence empty value local variable referenced before",
    "assignment name defined module concatenate convert string float comparison supported",
    "between instances maximum recursion depth exceeded dictionary changed size during",
    "iteration s serializable codec decode encode byte position character input should valid",
) for word in line.split())


@dataclass(frozen=True)
class Crash:
    fingerprint: str
    exception: str
    message: str
    path: str
    function: str
    line: int
    frames: tuple[dict[str, Any], ...]
    at: datetime


def parse_traceback(text: str, at: datetime) -> Crash | None:
    """The crash a Python traceback describes, or None when it is not a bug in NEXUS."""
    lines = [x for x in text.strip().splitlines() if x.strip()]
    # The exception's own message can span lines: the type is on the first unindented line
    # after the last frame.
    found = list(_FRAME.finditer(text))
    if not found:
        return None
    tail = [x for x in text[found[-1].end():].splitlines()[1:] if x and not x[0].isspace()]
    last = _LAST.match((tail or lines[-1:])[0].strip())
    if last is None:
        return None
    exception = last["type"].rsplit(".", 1)[-1]
    if exception in _CONDITIONS:
        return None
    frames = []
    for m in found:
        own = _OWN.search(m["file"].replace("\\", "/"))
        if own and "/site-packages/" not in m["file"].replace("\\", "/"):
            frames.append({"path": own[1], "line": int(m["line"]), "function": m["func"][:120]})
    if not frames:
        return None
    where = frames[-1]
    # No line number: it changes with every edit above it.
    key = f"{exception}|{where['path']}|{where['function']}"
    return Crash(hashlib.sha256(key.encode()).hexdigest()[:32], exception[:120],
                 (last["message"] or "")[:500], where["path"], where["function"], where["line"],
                 tuple(frames[-6:]), at)


def read_crashes(log_dir: Path, since: datetime | None) -> Iterator[Crash]:
    """Crashes logged after ``since``, oldest first, from the current and the rotated logs."""
    files = sorted(log_dir.glob(f"{LOG_FILE}.*"), key=lambda p: p.name, reverse=True)
    for path in [*files, log_dir / LOG_FILE]:
        if not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if '"exc"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                    at = datetime.fromisoformat(entry["ts"]).astimezone(UTC)
                except (ValueError, KeyError, TypeError):
                    continue
                if since is not None and at <= since:
                    continue
                if entry.get("level") not in ("ERROR", "CRITICAL"):
                    continue
                crash = parse_traceback(str(entry.get("exc") or ""), at)
                if crash is not None:
                    yield crash


def protected(path: str) -> str | None:
    """Why NEXUS may not patch this file itself, or None (docs/SECURITY_MODEL.md §7)."""
    risk = classify_changes([FileChange(path, added=1)])
    return "; ".join(risk.reasons) if risk.tier == "critical" else None


def public_words(message: str, source: str) -> str:
    """The message with every word removed that is not already in NEXUS's public source.

    A crash message can carry a private repository's name, a path or a value. The repair prompt
    and a later pull request are public, so only words of the crashing file (and Python's own
    names) stay; anything else becomes "…"."""
    import builtins

    known = set(_WORD.findall(source)) | set(dir(builtins)) | _PYTHON_SAYS
    out = _WORD.sub(lambda m: m[0] if m[0] in known else "…", message)
    out = re.sub(r"[^\s\w'\".,:;()\[\]…-]+|\d+", "…", out)
    return re.sub(r"…(?:[\s.,:;'\"()\[\]_-]*…)+", "…", out).strip()[:300]
