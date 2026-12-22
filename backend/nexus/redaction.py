"""Secret redaction applied to every log record and audit entry.

Security-critical: NEXUS self-improvement patches may not modify this file (SECURITY_MODEL §7).
"""

from __future__ import annotations

import logging
import re
from typing import Any

MASK = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    # GitHub tokens: classic, OAuth, user-to-server, server-to-server, refresh, fine-grained
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,255}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"),
    # Google API keys
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    # Groq keys
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
    # Sarvam AI and similar keys (sk_<id>_<secret>): a long last part and a digit somewhere, so
    # ordinary names such as sk_learn_model are left alone
    re.compile(r"\bsk_(?=[A-Za-z0-9_]*[0-9])(?:[A-Za-z0-9]+_)*[A-Za-z0-9]{16,}\b"),
    # Anthropic / OpenAI style keys
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{20,}\b"),
    # Telegram bot tokens (<bot id>:<secret>)
    re.compile(r"\d{6,12}:[A-Za-z0-9_\-]{30,}"),  # no word boundary: often follows "/bot" in URLs
    # AWS access key ids
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # PEM private keys
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL
    ),
)

# Authorization header values: keep the scheme word, mask the credential.
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|token|basic)\s+[A-Za-z0-9_\-\.=+/]{16,}")

_SENSITIVE_KEYS = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|authorization)")


def redact(text: str) -> str:
    """Return ``text`` with every recognised credential replaced by ``[REDACTED]``."""
    for pattern in _PATTERNS:
        text = pattern.sub(MASK, text)
    return _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} {MASK}", text)


def redact_obj(value: Any) -> Any:
    """Recursively redact strings in JSON-like data; values under sensitive keys are masked."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _SENSITIVE_KEYS.search(key) and item not in (None, ""):
                out[key] = MASK
            else:
                out[key] = redact_obj(item)
        return out
    if isinstance(value, list | tuple):
        return [redact_obj(v) for v in value]
    return value


class RedactingFilter(logging.Filter):
    """Logging filter that redacts the fully formatted message of every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # malformed args: keep the raw template
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True
