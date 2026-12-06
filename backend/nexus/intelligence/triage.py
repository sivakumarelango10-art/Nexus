"""Human triage of findings: mark a false positive or an accepted risk, or reopen one.

The decision is stored on every row of that finding (same repository + fingerprint), carried
to later scans, audit-logged with the reason, and excluded from the health score. Nothing is
deleted: a dismissed finding is still listed with its status.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus import audit
from nexus.db.models import Repository, RepositoryScan, ScanFinding
from nexus.db.session import Database
from nexus.intelligence.coverage import capped_health
from nexus.intelligence.findings import Finding, health_score
from nexus.redaction import redact

TRIAGE_STATUSES = ("false_positive", "accepted_risk", "open")
_MUTABLE = ("open", "fixing", "false_positive", "accepted_risk")


class TriageError(ValueError):
    pass


def triage_finding(db: Database, finding_id: int, status: str, reason: str,
                   actor: str = "user") -> dict[str, object]:
    if status not in TRIAGE_STATUSES:
        raise TriageError(f"status must be one of {', '.join(TRIAGE_STATUSES)}")
    reason = redact(" ".join(reason.split()))[:500]
    if status != "open" and len(reason) < 5:
        raise TriageError("give a short reason (at least 5 characters) for the record")
    with db.session() as s:
        row = s.get(ScanFinding, finding_id)
        if row is None:
            raise TriageError(f"finding {finding_id} does not exist")
        if row.status not in _MUTABLE:
            raise TriageError(f"finding {finding_id} is {row.status}; only open or dismissed "
                              "findings can be triaged")
        repo = s.get(Repository, row.repository_id)
        rows = list(s.scalars(select(ScanFinding).where(
            ScanFinding.repository_id == row.repository_id,
            ScanFinding.fingerprint == row.fingerprint,
            ScanFinding.status.in_(_MUTABLE))))
        before = row.status
        for r in rows:
            r.status = status
        s.flush()
        health = rescore(s, row.repository_id)
        audit.append(s, actor, f"finding.{status}", repo.full_name if repo else None,
                     {"finding_id": finding_id, "fingerprint": row.fingerprint,
                      "rule": f"{row.tool}:{row.rule}", "path": row.path, "from": before,
                      "reason": reason, "rows": len(rows), "health": health})
        return {"id": finding_id, "status": status, "rows": len(rows), "from": before,
                "health": health}


def rescore(s: Session, repo_id: int) -> int | None:
    """Recompute the latest scan's health without dismissed findings, keeping its coverage
    cap. Returns the repository's new health (None when it cannot be scored)."""
    scan = s.scalars(select(RepositoryScan).where(
        RepositoryScan.repository_id == repo_id,
        RepositoryScan.status.in_(("succeeded", "partial"))).order_by(
        RepositoryScan.id.desc()).limit(1)).first()
    repo = s.get(Repository, repo_id)
    if scan is None or repo is None:
        return None
    live = [Finding(f.tool, f.rule, f.severity, f.confidence, f.category, f.message, f.path,
                    f.line) for f in s.scalars(select(ScanFinding).where(
                        ScanFinding.scan_id == scan.id,
                        ScanFinding.status.in_(("open", "fixing"))))]
    coverage = float((scan.summary or {}).get("coverage", 1.0))
    scan.health_score = capped_health(health_score(live), scan.status, coverage)
    repo.health_score = scan.health_score
    return scan.health_score
