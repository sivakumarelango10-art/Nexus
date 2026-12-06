"""Structured JSON logging with mandatory secret redaction."""

from __future__ import annotations

import json
import logging
import logging.handlers
from datetime import UTC, datetime
from pathlib import Path

from nexus.redaction import RedactingFilter, redact


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(log_dir: Path | None, level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    console.addFilter(RedactingFilter())
    root.addHandler(console)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "nexus.jsonl", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(JsonFormatter())
        file_handler.addFilter(RedactingFilter())
        root.addHandler(file_handler)

    # httpx logs full URLs at INFO; keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def rotate_logs(log_dir: Path, max_bytes: int = 10_000_000, keep: int = 5) -> dict[str, list[str]]:
    """Size-based rotation for logs written by shell redirection or `Popen` (scheduler.log,
    dashboard.log, …), which no logging handler rotates. `x.log` → `x.log.1` … `x.log.<keep>`.
    A file another process holds open cannot be renamed on Windows: it is skipped and retried
    on the next cycle. Only `*.log` files directly in log_dir are touched."""
    done: dict[str, list[str]] = {"rotated": [], "skipped": []}
    if not log_dir.is_dir():
        return done
    for log in sorted(log_dir.glob("*.log")):
        try:
            if not log.is_file() or log.stat().st_size < max_bytes:
                continue
            oldest = log.with_name(f"{log.name}.{keep}")
            oldest.unlink(missing_ok=True)
            for i in range(keep - 1, 0, -1):
                older = log.with_name(f"{log.name}.{i}")
                if older.exists():
                    older.replace(log.with_name(f"{log.name}.{i + 1}"))
            log.replace(log.with_name(f"{log.name}.1"))
            done["rotated"].append(log.name)
        except OSError:
            done["skipped"].append(log.name)
    return done
