"""Host subprocess helper: argument lists only (never a shell), timeouts, redacted output."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from nexus.redaction import redact

MAX_CAPTURE = 2_000_000


@dataclass(frozen=True)
class ProcessResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_s: float = 120,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> ProcessResult:
    """Run a command without a shell. Output is truncated and secret-redacted."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            list(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=dict(env) if env is not None else None,
            input=input_text,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = _text(exc.stdout)
        err = _text(exc.stderr)
        return ProcessResult(tuple(args), -1, redact(out[-MAX_CAPTURE:]),
                             redact(err[-MAX_CAPTURE:]), timed_out=True)
    except FileNotFoundError as exc:
        return ProcessResult(tuple(args), 127, "", f"executable not found: {exc.filename}")
    stdout = completed.stdout if isinstance(completed.stdout, str) else ""
    stderr = completed.stderr if isinstance(completed.stderr, str) else ""
    return ProcessResult(
        tuple(args),
        completed.returncode,
        redact(stdout[-MAX_CAPTURE:]),
        redact(stderr[-MAX_CAPTURE:]),
    )


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""
