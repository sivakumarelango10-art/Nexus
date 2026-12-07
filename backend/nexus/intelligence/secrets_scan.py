"""Host-side secret scan of a checkout (read-only; reports location, never the value)."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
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
_VENDOR_PREFIX = re.compile(r"^npg_", re.IGNORECASE)
_PLACEHOLDER_PASSWORDS = {"password", "passwd", "pass", "postgres", "secret", "pwd", "root",
                          "admin", "test", "mypassword", "123456"}


def _is_placeholder(rule: str, value: str) -> bool:
    if _PLACEHOLDER.search(value):
        return True
    if rule == "postgres-url-with-password":
        m = _DB_URL.search(value)
        # a vendor prefix (Neon's `npg_`) in front of a placeholder word is still a placeholder
        password = _VENDOR_PREFIX.sub("", m["password"]) if m else ""
        if m and (password.lower() in _PLACEHOLDER_PASSWORDS
                  or password.startswith(("$", "{", "[", "%"))):
            return True  # documentation value such as user:password@localhost
    return False


def is_placeholder(rule: str, value: str) -> bool:
    """True when a match is a documentation value (`user:password@localhost`, `${VAR}`)."""
    return _is_placeholder(rule, value)


_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|e2e|spec|fixtures?)/"
                        r"|(^|/)(test_[^/]*|conftest)\.py$|\.(test|spec)\.[cm]?[jt]sx?$")
_DOC_PATH = re.compile(r"(^|/)docs?/|\.(md|mdx|rst|txt|adoc)$", re.IGNORECASE)
_CI_PATH = re.compile(r"(^|/)\.github/workflows/|(^|/)(docker-)?compose[^/]*\.ya?ml$")
# hosts that only mean "this machine / the compose service": matched in text, never bound
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1",  # noqa: S104
                "db", "postgres", "database", "host.docker.internal", "pg"}
_KEY_BODY = re.compile(r"^[\s\"'`]*[A-Za-z0-9+/]{40,}={0,2}[\s\"'`,]*$")


def path_context(rel: str) -> str:
    """Where a match sits: test, docs, example, ci or source. Context lowers confidence; it
    never hides a match."""
    if _ENV_TEMPLATE.search(rel):
        return "example"
    if _TEST_PATH.search(rel):
        return "test"
    if _DOC_PATH.search(rel):
        return "docs"
    if _CI_PATH.search(rel):
        return "ci"
    return "source"


def _an(word: str) -> str:
    return f"{'an' if word[:1] in 'aeiou' else 'a'} {word}"


def classify(rule: str, value: str, rel: str, following: list[str]) -> tuple[str, str]:
    """(confidence, evidence) for one match. Only a match in application source with real
    material is "confirmed"; fixtures, docs and local development values are downgraded and
    say why, so they can be reviewed or dismissed instead of drowning real leaks."""
    context = path_context(rel)
    if rule == "private-key":
        if not any(_KEY_BODY.match(line) for line in following[:3]):
            return "smell", f"key header only, no key material follows ({context} file)"
        if context != "source":
            return "probable", f"key material in {_an(context)} file"
        return "confirmed", "key header followed by key material"
    if rule == "postgres-url-with-password":
        m = _DB_URL.search(value)
        host = (m["host"].lower() if m else "")
        if host in _LOCAL_HOSTS:
            return "smell", f"local development database ({host}) in {_an(context)} file"
        if context != "source":
            return "probable", f"database URL with a password in {_an(context)} file"
        return "confirmed", "database URL with a password for a non-local host"
    if context != "source":
        return "probable", f"token-shaped value in {_an(context)} file"
    return "confirmed", "token-shaped value in application source"


KEY_FILE = "secret-fingerprint.key"


def load_fingerprint_key(data_dir: Path) -> bytes:
    """This installation's key for secret-value digests, created once (32 random bytes).

    The key keeps digests of short or guessable secrets from being reversed by anyone who
    sees a fingerprint. Losing it changes secret fingerprints once: those findings then show
    as new and need triage again; nothing is hidden."""
    path = data_dir / KEY_FILE
    try:
        key = path.read_bytes()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # created by a concurrent scan a moment ago
        return path.read_bytes()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


def value_digest(key: bytes, value: str) -> str:
    """Keyed digest of a matched value; the value itself is never stored or shown."""
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def scan_secrets(root: Path, max_findings: int = 200, key: bytes | None = None) -> list[Finding]:
    """Report possible secrets by location. ``key`` makes per-value fingerprints stable across
    scans (pass :func:`load_fingerprint_key`); without one a per-call key still keeps distinct
    values apart within this scan."""
    key = key or secrets.token_bytes(32)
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
            lines = text.splitlines()
            for lineno, line in enumerate(lines, start=1):
                if len(line) > 4000:
                    continue
                for rule, pattern, severity in RULES:
                    match = pattern.search(line)
                    if not match or _is_placeholder(rule, match.group(0)):
                        continue
                    confidence, evidence = classify(rule, match.group(0), rel,
                                                    lines[lineno:lineno + 3])
                    findings.append(Finding(
                        "nexus-secrets", rule, severity, confidence, "secret",
                        f"possible {rule.replace('-', ' ')} (value not shown)", rel, lineno,
                        evidence, value_digest(key, match.group(0))))
                    if len(findings) >= max_findings:
                        return findings
    return findings
