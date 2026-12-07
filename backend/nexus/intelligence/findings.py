"""Finding model shared by all scanners."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass

SEVERITIES = ("critical", "high", "medium", "low", "info")
# confirmed: reproducible failure (type error, failing build) or verified secret pattern
# probable : strong evidence of a defect that still needs root-cause confirmation
# smell    : quality issue, not a defect
# info     : informational
CONFIDENCES = ("confirmed", "probable", "smell", "info")
CATEGORIES = ("build", "type", "lint", "security", "test", "dependency", "secret", "environment")


@dataclass(frozen=True)
class Finding:
    tool: str
    rule: str
    severity: str
    confidence: str
    category: str
    message: str
    path: str | None = None
    line: int | None = None
    evidence: str = ""  # why this confidence was chosen; not part of the fingerprint
    # Secret findings only: a keyed digest of the matched value (never the value). It makes
    # the fingerprint specific to one value, so dismissing a test fixture cannot also hide a
    # different, real secret later added to the same file under the same rule (D-14).
    discriminator: str = ""

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"bad severity {self.severity}")
        if self.confidence not in CONFIDENCES:
            raise ValueError(f"bad confidence {self.confidence}")
        if self.category not in CATEGORIES:
            raise ValueError(f"bad category {self.category}")

    @property
    def fingerprint(self) -> str:
        """Stable across scans when the same issue persists (line numbers excluded)."""
        key = f"{self.tool}|{self.rule}|{self.path}|{self.message[:200]}"
        if self.discriminator:
            key += f"|v:{self.discriminator}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

    @property
    def legacy_fingerprint(self) -> str:
        """The fingerprint before D-14 (no value digest): used only to recognise rows that
        earlier scans stored, so their history carries over and they are not called fixed."""
        key = f"{self.tool}|{self.rule}|{self.path}|{self.message[:200]}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "fingerprint": self.fingerprint}


_PENALTY = {
    ("confirmed", "critical"): 25, ("confirmed", "high"): 12, ("confirmed", "medium"): 5,
    ("confirmed", "low"): 2, ("probable", "critical"): 15, ("probable", "high"): 6,
    ("probable", "medium"): 2, ("probable", "low"): 1,
}


def health_score(findings: list[Finding]) -> int:
    """0-100. Smells and info do not lower health; repeated rules are capped."""
    penalty = 0.0
    per_rule: dict[str, float] = {}
    for f in findings:
        p = _PENALTY.get((f.confidence, f.severity), 0)
        if not p:
            continue
        key = f"{f.tool}:{f.rule}"
        used = per_rule.get(key, 0.0)
        add = min(p, max(0.0, 30 - used))  # one noisy rule can cost at most 30
        per_rule[key] = used + add
        penalty += add
    return max(0, round(100 - penalty))
