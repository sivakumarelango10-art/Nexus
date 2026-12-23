"""Deterministic risk tiers for a proposed change. Only `low` is ever merged automatically."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TIERS = ("low", "medium", "high", "critical")

_CRITICAL = [
    (re.compile(r"(^|/)\.env(\.|$)(?!example)"), "environment/secret file"),
    (re.compile(r"\.(pem|key|p12|pfx|jks)$"), "key material"),
    (re.compile(r"(^|/)(secrets?|credentials?)(/|\.|$)", re.I), "secrets path"),
    (re.compile(r"^\.github/workflows/"), "CI workflow (can exfiltrate secrets)"),
    (re.compile(r"(^|/)CODEOWNERS$|^\.github/(settings|branch)"), "repository governance"),
    (re.compile(r"^backend/nexus/(core/policy|audit|autonomy|updater|maintenance)/"
                r"|^backend/nexus/redaction\.py$|^backend/nexus/github/(writer|client|auth)\.py$"
                r"|^backend/nexus/workspace/clones\.py$|^backend/nexus/repair/merge_gate\.py$"
                r"|^backend/nexus/execution/sandbox\.py$|^scripts/windows/"
                r"|^docs/SECURITY_MODEL\.md$"),
     "NEXUS protected path"),
]
_HIGH = [
    (re.compile(r"auth|login|session|passw|oauth|jwt|token|permission|rbac|acl", re.I),
     "authentication / authorisation"),
    (re.compile(r"pay|billing|stripe|razorpay|checkout|invoice|wallet", re.I), "payments"),
    (re.compile(r"(^|/)(migrations?|alembic|prisma/migrations)/|\.sql$", re.I),
     "database migration"),
    (re.compile(r"(^|/)(Dockerfile|docker-compose[^/]*|\.gitlab-ci\.yml|vercel\.json|netlify\.toml)$"
                r"|\.tf$|(^|/)(k8s|helm|infra)/", re.I), "deployment / infrastructure"),
    (re.compile(r"(^|/)(middleware|security|csp|cors)[^/]*\.(ts|js|py)$", re.I),
     "security middleware"),
]
_MEDIUM = [
    (re.compile(r"(^|/)(package\.json|requirements[^/]*\.txt|pyproject\.toml|setup\.(py|cfg)"
                r"|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|uv\.lock|poetry\.lock)$"),
     "dependency manifest"),
    (re.compile(r"(^|/)(next|vite|webpack|tsconfig|babel|eslint)[^/]*\.(js|mjs|cjs|ts|json)$"),
     "build configuration"),
]
LOW_MAX_FILES, LOW_MAX_LINES = 3, 60
MEDIUM_MAX_FILES, MEDIUM_MAX_LINES = 10, 300


@dataclass(frozen=True)
class FileChange:
    path: str
    added: int = 0
    removed: int = 0
    deleted: bool = False
    created: bool = False


@dataclass
class RiskAssessment:
    tier: str
    reasons: list[str] = field(default_factory=list)

    @property
    def auto_mergeable(self) -> bool:
        return self.tier == "low"


def classify_changes(changes: list[FileChange]) -> RiskAssessment:
    if not changes:
        return RiskAssessment("critical", ["empty change set"])
    tier = 0
    reasons: list[str] = []

    def bump(level: int, reason: str) -> None:
        nonlocal tier
        tier = max(tier, level)
        if reason not in reasons:
            reasons.append(reason)

    for ch in changes:
        path = ch.path.replace("\\", "/")
        if path.startswith("/") or ".." in path.split("/"):
            bump(3, f"suspicious path {path!r}")
        for rules, level in ((_CRITICAL, 3), (_HIGH, 2), (_MEDIUM, 1)):
            for rx, why in rules:
                if rx.search(path):
                    bump(level, f"{why}: {path}")
        if ch.deleted:
            bump(1, f"deletes {path}")
    lines = sum(c.added + c.removed for c in changes)
    if len(changes) > MEDIUM_MAX_FILES or lines > MEDIUM_MAX_LINES:
        bump(2, f"large change ({len(changes)} files, {lines} lines)")
    elif len(changes) > LOW_MAX_FILES or lines > LOW_MAX_LINES:
        bump(1, f"non-trivial size ({len(changes)} files, {lines} lines)")
    if not reasons:
        reasons.append(f"small change ({len(changes)} files, {lines} lines), no sensitive paths")
    return RiskAssessment(TIERS[tier], reasons)
