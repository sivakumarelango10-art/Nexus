"""Merge gate (Phase 6). Every condition must hold; any doubt means "do not merge".

Conditions: the autonomy policy allows the merge (automatically only for `low` risk where the
mode and hard rules permit it; otherwise a person's approval pinned to this head SHA); the sandbox
verification passed; the PR is open, not a draft, authored by NEXUS, targets the default branch
from the expected `nexus/*` branch; its head SHA equals the SHA NEXUS verified and pushed (content
pinning: a git SHA covers the whole tree); its file list and line counts equal the recorded
patch; GitHub reports it mergeable/clean; and CI is green (or, for a repository without any CI,
the local sandbox verification is the required check). Branch protection is enforced by GitHub
itself at merge time and is never bypassed.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.github.client import GitHubClient

OK_CONCLUSIONS = {"success", "neutral", "skipped"}
BAD_MERGE_STATES = {"dirty", "blocked", "behind", "draft", "unstable"}


@dataclass(frozen=True)
class GateInput:
    full_name: str
    default_branch: str
    pr_number: int
    branch: str
    head_sha: str
    risk_tier: str
    verified: bool
    files: dict[str, tuple[int, int]]  # path -> (additions, deletions)
    author: str
    parent_sha: str | None = None
    base_sha: str | None = None
    diff_hash: str | None = None


@dataclass
class GateDecision:
    allowed: bool = False
    pending: bool = False
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "pending": self.pending, "reasons": self.reasons,
                "checks": self.checks}


async def evaluate(client: GitHubClient, policy: WritePolicy, gi: GateInput,
                   mergeable_polls: int = 5, poll_delay_s: float = 2.0) -> GateDecision:
    d = GateDecision()

    def fail(reason: str) -> GateDecision:
        d.reasons.append(reason)
        return d

    try:
        policy.check_merge_allowed(
            gi.full_name,
            gi.head_sha,
            branch=gi.branch,
            parent_sha=gi.parent_sha,
            base_sha=gi.base_sha,
            diff_hash=gi.diff_hash,
        )
    except PolicyViolation as exc:
        return fail(f"policy: {exc}")
    merge = policy.autonomy.decide_merge(gi.full_name, gi.risk_tier)
    d.checks["merge_permission"] = merge.permission
    if merge.permission == "deny":
        return fail("policy: merge is not permitted: " + "; ".join(merge.reasons[-2:]))
    if merge.permission == "approval":
        if policy.autonomy.approved(
            "merge", gi.full_name, gi.head_sha, branch=gi.branch,
            commit_sha=gi.head_sha, parent_sha=gi.parent_sha,
            base_sha=gi.base_sha, diff_hash=gi.diff_hash,
        ) is None:
            return fail(f"risk {gi.risk_tier}: waiting for a person's approval of this exact "
                        "head SHA")
        d.checks["approved"] = True
    elif gi.risk_tier != "low":
        return fail(f"risk tier is {gi.risk_tier}; only low-risk changes merge automatically")
    if not gi.verified:
        return fail("sandbox verification did not pass")

    repo = f"/repos/{gi.full_name}"
    pr: dict[str, Any] = {}
    for _ in range(max(1, mergeable_polls)):
        pr = await client.get_json(f"{repo}/pulls/{gi.pr_number}") or {}
        if pr.get("mergeable") is not None:
            break
        await asyncio.sleep(poll_delay_s)  # GitHub computes mergeability asynchronously
    if pr.get("state") != "open":
        return fail(f"PR is {pr.get('state')}")
    if pr.get("draft"):
        return fail("PR is a draft")
    if str(pr.get("user", {}).get("login", "")).lower() != gi.author.lower():
        return fail("PR was not opened by NEXUS")
    head, base = pr.get("head", {}), pr.get("base", {})
    if head.get("ref") != gi.branch or base.get("ref") != gi.default_branch:
        return fail("PR head/base branch differs from the job record")
    if head.get("sha") != gi.head_sha:
        return fail("PR head SHA changed after verification (pinned SHA mismatch)")
    if str(head.get("repo", {}).get("full_name", "")).lower() != gi.full_name.lower():
        return fail("PR comes from a fork")
    if pr.get("mergeable") is None:
        d.pending = True
        return fail("GitHub has not computed mergeability yet")
    if pr.get("mergeable") is not True:
        return fail("PR is not mergeable (conflict)")
    state = str(pr.get("mergeable_state", "unknown"))
    d.checks["mergeable_state"] = state

    files = await client.paginate(f"{repo}/pulls/{gi.pr_number}/files")
    remote = {str(f["filename"]): (int(f.get("additions", 0)), int(f.get("deletions", 0)))
              for f in files}
    if remote != gi.files:
        return fail("PR file list/line counts differ from the verified patch")

    runs_data = await client.get_json(f"{repo}/commits/{gi.head_sha}/check-runs",
                                      {"per_page": 100}) or {}
    runs = runs_data.get("check_runs", [])
    status = await client.get_json(f"{repo}/commits/{gi.head_sha}/status") or {}
    workflows = await client.get_json(f"{repo}/actions/workflows", allow=(404,)) or {}
    has_ci = int(workflows.get("total_count", 0)) > 0 or bool(status.get("statuses"))
    d.checks.update({"check_runs": len(runs), "status": status.get("state"), "has_ci": has_ci})
    if any(r.get("status") != "completed" for r in runs):
        d.pending = True
        return fail("CI checks are still running")
    bad = [r.get("name") for r in runs if r.get("conclusion") not in OK_CONCLUSIONS]
    if bad:
        return fail(f"CI checks failed: {', '.join(map(str, bad))}")
    if status.get("statuses") and status.get("state") != "success":
        if status.get("state") == "pending":
            d.pending = True
        return fail(f"commit status is {status.get('state')}")
    if has_ci and not runs and not status.get("statuses"):
        d.pending = True
        return fail("CI is configured but has not reported for this commit")
    if state in BAD_MERGE_STATES:
        d.pending = state in ("unstable",)
        return fail(f"mergeable_state is {state}")
    if not has_ci:
        d.reasons.append("no CI configured: local sandbox verification is the required check")
    d.allowed = True
    d.reasons.append("all merge conditions satisfied")
    return d
