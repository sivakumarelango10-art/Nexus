"""Fleet scan state: what NEXUS really knows about every repository, and what to refresh.

States (latest scan of each repository):
- `fresh`: complete under the current coverage model, at the repository's current HEAD and
  younger than `fresh_days`. `result` says `clean` or `findings`.
- `partial`: some checks could not run (coverage < 100 %); never reported as clean.
- `empty`: the repository has no commits; nothing to scan.
- `failed`: the scan itself failed (clone, sandbox…).
- `legacy`: scanned before the coverage model existed, so coverage and confidence are unknown.
  Treated as unverified, never as clean.
- `outdated`: was complete, but the repository moved on (new HEAD) or the scan is too old.
- `running`: a scan is in progress.
- `never`: no scan yet.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from nexus.db.models import Repository, RepositoryScan
from nexus.db.session import Database

STATES = ("fresh", "partial", "empty", "failed", "legacy", "outdated", "running", "never")
NEEDS_REFRESH = frozenset({"partial", "failed", "legacy", "outdated", "never"})


def classify(repo: Repository, scan: RepositoryScan | None, now: datetime,
             fresh_days: int = 7) -> dict[str, Any]:
    row: dict[str, Any] = {"repository": repo.full_name, "archived": repo.is_archived,
                           "private": repo.is_private, "scan_id": None, "result": None,
                           "coverage": None, "confidence": None, "age_days": None,
                           "behind_head": None, "reason": ""}
    if scan is None:
        return {**row, "state": "never", "reason": "no scan yet"}
    summary = dict(scan.summary or {})
    finished = scan.finished_at or scan.started_at
    age = (now - finished).total_seconds() / 86400 if finished else None
    behind = bool(scan.head_sha and repo.last_commit_sha and scan.head_sha != repo.last_commit_sha)
    row.update(scan_id=scan.id, result=summary.get("result"), coverage=summary.get("coverage"),
               confidence=summary.get("confidence"),
               age_days=round(age, 1) if age is not None else None, behind_head=behind)
    if scan.status == "running":
        return {**row, "state": "running", "reason": "scan in progress"}
    if scan.status == "failed" or summary.get("result") == "failed":
        return {**row, "state": "failed", "reason": (scan.error or "scan failed")[:200]}
    if scan.status == "empty" or summary.get("result") == "empty":
        return {**row, "state": "empty", "reason": "no commits"}
    if summary.get("result") is None or summary.get("confidence") is None:
        return {**row, "state": "legacy", "coverage": None,  # the old figure was not measured
                "reason": "scanned before the coverage model: coverage and confidence unknown"}
    if scan.status == "partial" or summary.get("result") == "partial":
        cov = summary.get("coverage")
        pct = f"{round(float(cov) * 100)} %" if isinstance(cov, int | float) else "unknown"
        return {**row, "state": "partial", "reason": f"coverage {pct}"}
    if behind:
        return {**row, "state": "outdated", "reason": "the repository has new commits"}
    if age is not None and age > fresh_days:
        return {**row, "state": "outdated", "reason": f"older than {fresh_days} days"}
    return {**row, "state": "fresh", "reason": str(summary.get("result"))}


def fleet_status(db: Database, *, now: datetime | None = None,
                 fresh_days: int = 7) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    with db.session() as s:
        repos = list(s.scalars(select(Repository).order_by(Repository.full_name)))
        for repo in repos:
            scan = s.scalars(select(RepositoryScan).where(
                RepositoryScan.repository_id == repo.id).order_by(
                RepositoryScan.id.desc()).limit(1)).first()
            rows.append(classify(repo, scan, now, fresh_days))
    counts = Counter(r["state"] for r in rows)
    fresh = Counter(r["result"] for r in rows if r["state"] == "fresh")
    return {
        "generated_at": now.isoformat(), "fresh_days": fresh_days, "total": len(rows),
        "counts": {state: counts.get(state, 0) for state in STATES},
        "fresh_results": dict(fresh),
        "refresh": [r["repository"] for r in rows if r["state"] in NEEDS_REFRESH],
        "repositories": rows,
    }
