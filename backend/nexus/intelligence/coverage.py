"""Explicit scan coverage: what was checked, what was not, and how far the verdict can be trusted.

A scan only earns "clean" when every applicable check ran to completion. Anything less is
"partial", and its health score is capped by its coverage so an incomplete scan can never show
100 (or, below half coverage, any score at all).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# step-name prefix -> category. Install steps prepare analysis; they are not analysis themselves.
CATEGORY_OF = {
    "python-tools": "install", "python-deps": "install", "node-install": "install",
    "prisma-generate": "install", "java-deps": "install",
    "ruff": "lint", "eslint": "lint",
    "tsc": "typecheck",
    "pytest": "test", "node-test": "test", "java-test": "test",
    "node-build": "build", "java-compile": "build",
    "bandit": "security", "pip-audit": "security", "npm-audit": "security",
    "java-static": "security",
}
CATEGORIES = ("install", "lint", "typecheck", "test", "build", "security")
# worst first: one failed step makes the whole category failed
_RANK = {"failed": 0, "timed_out": 1, "skipped": 2, "passed": 3}
MIN_SCORED_COVERAGE = 0.5
ACTIONABLE = ("confirmed", "probable")


def category(step_name: str) -> str:
    return CATEGORY_OF.get(step_name.split(":", 1)[0], "other")


def step_state(step: dict[str, Any]) -> str:
    if "skipped" in step:
        return "skipped"
    if step.get("timed_out"):
        return "timed_out"
    return "passed" if step.get("exit_code") in (0, None) else "failed"


def coverage_of(steps: list[dict[str, Any]]) -> float:
    """Share of applicable analysis checks that ran to completion (installs excluded)."""
    analysis = [x for x in steps if x.get("analysis", True)]
    done = [x for x in analysis if step_state(x) in ("passed", "failed")]
    return round(len(done) / len(analysis), 2) if analysis else 1.0


def capped_health(score: int | None, status: str, coverage: float) -> int | None:
    """Complete scans keep their score. Partial scans are capped at their coverage (so never
    100) and get no score at all below MIN_SCORED_COVERAGE: too little ran to judge."""
    if score is None or status not in ("succeeded", "partial"):
        return None
    if status == "succeeded":
        return score
    if coverage < MIN_SCORED_COVERAGE:
        return None
    return min(score, int(coverage * 100), 99)


def coverage_report(steps: list[dict[str, Any]], status: str,
                    findings: Iterable[Any] = ()) -> dict[str, Any]:
    """The coverage block stored on every scan summary and shown on the dashboard."""
    analysis = [x for x in steps if x.get("analysis", True)]
    states = [step_state(x) for x in analysis]
    per_category: dict[str, str] = {}
    for name in CATEGORIES:
        mine = [step_state(x) for x in steps if category(str(x.get("name", ""))) == name]
        per_category[name] = min(mine, key=_RANK.__getitem__) if mine else "not_applicable"
    coverage = coverage_of(steps) if status in ("succeeded", "partial") else 0.0
    # the secret scan runs in-process on every cloned scan and always completes
    secret_scan = status in ("succeeded", "partial")
    checks = {
        "applicable": len(analysis) + (1 if secret_scan else 0),
        "completed": states.count("passed") + states.count("failed") + (1 if secret_scan else 0),
        "skipped": states.count("skipped"),
        "timed_out": states.count("timed_out"),
        "failed_prerequisites": [str(x["name"]) for x in steps
                                 if not x.get("analysis", True) and step_state(x) != "passed"],
    }
    tool_checks = len(analysis)
    if status not in ("succeeded", "partial"):
        confidence = "none"
    elif coverage < MIN_SCORED_COVERAGE:
        confidence = "low"
    elif coverage < 1.0 or tool_checks == 0:
        confidence = "medium"  # secrets-only scans never claim more than medium
    else:
        confidence = "high"
    actionable = sum(1 for f in findings if getattr(f, "confidence", "") in ACTIONABLE)
    if status in ("failed", "empty", "cancelled"):
        result = status
    elif status == "partial":
        result = "partial"
    else:
        result = "findings" if actionable else "clean"
    return {"result": result, "coverage": coverage, "confidence": confidence,
            "checks": checks, "categories": per_category}
