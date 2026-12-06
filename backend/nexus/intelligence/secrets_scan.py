"""Host-side secret scan of a checkout (read-only; reports location, never the value)."""

from __future__ import annotations

import os
import re
from pathlib import Path

from nexus.intelligence.findings import Finding

_SKIP_DIRS = {".git", "node_modules", ".next", "dist", "build", ".venv", "venv", "__pycache__",
              "vendor", "coverage"}
_TEXT_EXT_MAX = 512_000

RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,255}\b"), "critical"),
    ("github-fine-grained-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,255}\b"), "critical"),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "high"),
    ("groq-api-key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b"), "high"),
    ("openai-api-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}\b"), "high"),
    ("anthropic-api-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{40,}\b"), "high"),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "critical"),
    ("stripe-secret-key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}\b"), "critical"),
    ("slack-token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"), "high"),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
     "critical"),
    ("supabase-service-role-jwt",
     re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]*cm9sZSI6InNlcnZpY2Vfcm9sZS[A-Za-z0-9_\-]*\.[A-Za-z0-9_\-]{10,}"),
     "critical"),
    ("postgres-url-with-password",
     re.compile(r"\bpostgres(?:ql)?://[^:\s/]+:[^@\s/]{6,}@[^\s'\"]+"), "high"),
)
_ENV_FILE = re.compile(r"(^|/)\.env(\.[A-Za-z0-9_-]+)?$")
_ENV_TEMPLATE = re.compile(r"\.(example|sample|template|dist)$")
_PLACEHOLDER = re.compile(r"(?i)(xxxx|your[_-]?|example|placeholder|dummy|changeme|<[^>]+>)")
_DB_URL = re.compile(r"://(?P<user>[^:\s/]+):(?P<password>[^@\s/]+)@(?P<host>[^:/\s'\"]+)")
_PLACEHOLDER_PASSWORDS = {"password", "passwd", "pass", "postgres", "secret", "pwd", "root",
                          "admin", "test", "mypassword", "123456"}


def _is_placeholder(rule: str, value: str) -> bool:
    if _PLACEHOLDER.search(value):
        return True
    if rule == "postgres-url-with-password":
        m = _DB_URL.search(value)
        if m and (m["password"].lower() in _PLACEHOLDER_PASSWORDS
                  or m["password"].startswith(("$", "{", "[", "%"))):
            return True  # documentation value such as user:password@localhost
    return False


def scan_secrets(root: Path, max_findings: int = 200) -> list[Finding]:
    findings: list[Finding] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            if _ENV_FILE.search(rel) and not _ENV_TEMPLATE.search(rel):
                findings.append(Finding(
                    "nexus-secrets", "committed-env-file", "high", "probable", "secret",
                    "environment file is committed to the repository", rel, None))
            try:
                if full.stat().st_size > _TEXT_EXT_MAX:
                    continue
                data = full.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:4096]:
                continue  # binary
            text = data.decode("utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if len(line) > 4000:
                    continue
                for rule, pattern, severity in RULES:
                    match = pattern.search(line)
                    if not match or _is_placeholder(rule, match.group(0)):
                        continue
                    findings.append(Finding(
                        "nexus-secrets", rule, severity, "confirmed", "secret",
                        f"possible {rule.replace('-', ' ')} (value not shown)", rel, lineno))
                    if len(findings) >= max_findings:
                        return findings
    return findings
