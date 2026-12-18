"""Host subprocess helper: argument lists only (never a shell), timeouts, redacted output."""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from nexus.redaction import redact

MAX_CAPTURE = 2_000_000
CancelHook = Callable[[], bool]


@dataclass(frozen=True)
class ProcessResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


def _is_cancelled(cancel_event: threading.Event | None,
                  should_cancel: CancelHook | None) -> bool:
    return bool((cancel_event is not None and cancel_event.is_set())
                or (should_cancel is not None and should_cancel()))


def _drain_stream(stream: IO[bytes] | None, sink: deque[bytes], max_bytes: int) -> None:
    if stream is None:
        return
    total = 0
    try:
        while chunk := stream.read(65536):
            sink.append(chunk)
            total += len(chunk)
            while total > max_bytes and len(sink) > 1:
                removed = sink.popleft()
                total -= len(removed)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def _write_input(stream: IO[bytes] | None, payload: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(payload)
        stream.flush()
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            stream.close()


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=2.0)


def _decode_tail(chunks: deque[bytes]) -> str:
    raw = b"".join(chunks)[-MAX_CAPTURE:]
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return redact(text[-MAX_CAPTURE:])


def run(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_s: float = 120,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    cancel_event: threading.Event | None = None,
    should_cancel: CancelHook | None = None,
    poll_s: float = 0.2,
) -> ProcessResult:
    """Run a command without a shell. Supports bounded cancellation polling, timeouts, and
    redacted tail capture."""
    if _is_cancelled(cancel_event, should_cancel):
        return ProcessResult(tuple(args), -1, "", "cancelled before start", cancelled=True)
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, shell=False
            list(args),
            cwd=cwd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env) if env is not None else None,
        )
    except FileNotFoundError as exc:
        return ProcessResult(tuple(args), 127, "", f"executable not found: {exc.filename}")

    out_chunks: deque[bytes] = deque()
    err_chunks: deque[bytes] = deque()
    out_t = threading.Thread(target=_drain_stream,
                             args=(proc.stdout, out_chunks, MAX_CAPTURE * 2), daemon=True)
    err_t = threading.Thread(target=_drain_stream,
                             args=(proc.stderr, err_chunks, MAX_CAPTURE * 2), daemon=True)
    out_t.start()
    err_t.start()
    in_t: threading.Thread | None = None
    if input_text is not None:
        in_t = threading.Thread(target=_write_input,
                                args=(proc.stdin, input_text.encode("utf-8")), daemon=True)
        in_t.start()

    deadline = time.monotonic() + max(0.0, timeout_s)
    timed_out = False
    cancelled = False
    step = max(0.02, min(poll_s, 1.0))
    try:
        while proc.poll() is None:
            if _is_cancelled(cancel_event, should_cancel):
                cancelled = True
                _stop_process(proc)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _stop_process(proc)
                break
            wait_for = min(step, remaining)
            if cancel_event is not None:
                cancel_event.wait(timeout=wait_for)
            else:
                time.sleep(wait_for)
    except BaseException:
        _stop_process(proc)
        raise
    finally:
        out_t.join(timeout=1.0)
        err_t.join(timeout=1.0)
        if in_t is not None:
            in_t.join(timeout=1.0)

    code = proc.returncode if proc.returncode is not None else -1
    if timed_out or cancelled:
        code = -1
    return ProcessResult(
        tuple(args),
        code,
        _decode_tail(out_chunks),
        _decode_tail(err_chunks),
        timed_out=timed_out,
        cancelled=cancelled,
    )
