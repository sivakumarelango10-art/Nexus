"""Fail-closed live GitHub branch protection and ruleset verification."""

from __future__ import annotations

import fnmatch
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.db.models import AuditLog, RepositoryPolicy
from nexus.db.session import Database
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted


class ProtectionError(RuntimeError):
    """Raised when live GitHub branch protection fails or cannot be verified."""


@dataclass(frozen=True)
class ProtectionReport:
    verified: bool
    status: str
    repository: str
    checked_at: str
    default_branch: str | None = None
    default_head_sha: str | None = None
    target_branch: str | None = None
    target_exists: bool = False
    default_protected: bool = False
    classic_protection: dict[str, Any] | None = None
    branch_rules: list[dict[str, Any]] = field(default_factory=list)
    repo_rulesets: list[dict[str, Any]] = field(default_factory=list)
    target_rules: list[dict[str, Any]] = field(default_factory=list)
    waiver_used: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _has_audited_unprotected_waiver(db: Database, full_name: str) -> bool:
    key = full_name.strip().lower()
    with db.session() as s:
        row = s.get(RepositoryPolicy, key)
        if row is None or row.allow_unprotected_default_branch is not True:
            return False
        audit_row = s.scalars(
            select(AuditLog)
            .where(
                AuditLog.action == "autonomy.repo_policy_changed",
                func.lower(AuditLog.target) == key,
            )
            .order_by(AuditLog.id.desc())
            .limit(20)
        ).all()
    for entry in audit_row:
        changes = dict((entry.details or {}).get("changes") or {})
        if "allow_unprotected_default_branch" in changes:
            val = changes["allow_unprotected_default_branch"]
            return isinstance(val, list) and len(val) == 2 and val[1] is True
    return False


def _rules_protect_branch(rules: list[dict[str, Any]]) -> bool:
    protective = {"deletion", "non_fast_forward", "pull_request", "required_status_checks"}
    return any(str(rule.get("type") or "").lower() in protective for rule in rules)


def _ref_matches_pattern(pattern: str, ref: str, default_branch: str) -> bool:
    pat = str(pattern or "").strip()
    if not pat:
        return False
    if pat in ("~DEFAULT_BRANCH", "~ALL", ref, default_branch):
        return True
    if any(ch in pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatchcase(ref, pat) or fnmatch.fnmatchcase(default_branch, pat)
    return False


def _ruleset_targets_default(rs: dict[str, Any], default_branch: str) -> bool:
    if str(rs.get("enforcement") or "").lower() != "active":
        return False
    ref = f"refs/heads/{default_branch}"
    cond = rs.get("conditions") or {}
    ref_name = cond.get("ref_name") if isinstance(cond, dict) else None
    include = ref_name.get("include") if isinstance(ref_name, dict) else []
    exclude = ref_name.get("exclude") if isinstance(ref_name, dict) else []
    if isinstance(exclude, list) and any(
        _ref_matches_pattern(str(pat), ref, default_branch) for pat in exclude
    ):
        return False
    return isinstance(include, list) and any(
        _ref_matches_pattern(str(pat), ref, default_branch) for pat in include
    )


def _rulesets_active_for_default(rulesets: list[dict[str, Any]], default_branch: str) -> bool:
    for rs in rulesets:
        if not isinstance(rs, dict) or not _ruleset_targets_default(rs, default_branch):
            continue
        rules = rs.get("rules")
        if isinstance(rules, list) and _rules_protect_branch(rules):
            return True
    return False


def _target_branch_blocked_by_rules(rules: list[dict[str, Any]]) -> bool:
    blocking = {"creation", "lock_branch"}
    return any(str(rule.get("type") or "").lower() in blocking for rule in rules)


async def _fetch_optional(
    client: GitHubClient, path: str
) -> tuple[int, Any | None, str]:
    try:
        data = await client.get_json(path)
        return 200, data, ""
    except RateLimitExhausted as exc:
        raise ProtectionError(
            f"GitHub API rate limit while querying {path}: {exc}"
        ) from exc
    except GitHubError as exc:
        lower = str(exc).lower()
        if exc.status == 429 or (
            exc.status == 403
            and any(
                tok in lower
                for tok in ("rate limit", "abuse detection", "too many requests", "retry after")
            )
        ):
            raise ProtectionError(
                f"GitHub API rate limit while querying {path}: {exc}"
            ) from exc
        if exc.status in (403, 404):
            return exc.status, None, str(exc)
        raise ProtectionError(
            f"GitHub API error ({exc.status}) querying {path}: {exc}"
        ) from exc


async def verify_live_protection(
    client: GitHubClient,
    settings: Settings,
    db: Database,
    full_name: str,
    target_branch: str,
    *,
    require_protected_default: bool | None = None,
) -> ProtectionReport:
    """Verify repository ownership, live default branch, protection/rulesets, and target state.

    Fails closed on cached-only data, 403/404/429/5xx protection failures, forks/archives, or
    already-existing target branches.
    """
    checked_at = datetime.now(UTC).isoformat()
    key = full_name.strip().lower()
    if key.count("/") != 1:
        raise ProtectionError(f"invalid repository name {full_name!r}")
    owner, name = key.split("/", 1)
    if owner != settings.github_owner.lower():
        raise ProtectionError(f"{full_name}: not owned by {settings.github_owner}")

    req_prot = (
        settings.branch_push_require_protected_default
        if require_protected_default is None
        else require_protected_default
    )
    repo_path = f"/repos/{quote(owner)}/{quote(name)}"
    try:
        repo = await client.get_json(repo_path, allow=(404,))
    except GitHubError as exc:
        raise ProtectionError(
            f"failed to fetch live repository metadata for {full_name}: {exc}"
        ) from exc
    if not isinstance(repo, dict):
        return ProtectionReport(
            False, "not_found", key, checked_at, target_branch=target_branch,
            reason=f"repository {full_name} not found on GitHub",
        )

    live_full = str(repo.get("full_name") or "").lower()
    if live_full != key:
        return ProtectionReport(
            False, "owner_mismatch", key, checked_at, target_branch=target_branch,
            reason=f"repository full_name mismatch ({live_full!r} != {key!r})",
        )
    if repo.get("fork") or repo.get("archived") or repo.get("disabled"):
        return ProtectionReport(
            False, "ineligible_repo", key, checked_at, target_branch=target_branch,
            reason="repository is forked, archived, or disabled",
        )
    perms = repo.get("permissions")
    if isinstance(perms, dict) and perms.get("push") is False:
        return ProtectionReport(
            False, "not_writable", key, checked_at, target_branch=target_branch,
            reason="authenticated credential lacks push permission",
        )

    default_branch = str(repo.get("default_branch") or "").strip()
    if not default_branch:
        return ProtectionReport(
            False, "missing_default_branch", key, checked_at, target_branch=target_branch,
            reason="live repository metadata has no default_branch",
        )

    q_def = quote(default_branch, safe="")
    try:
        branch_info = await client.get_json(f"{repo_path}/branches/{q_def}", allow=(404,))
    except GitHubError as exc:
        raise ProtectionError(
            f"failed to inspect default branch {default_branch!r} on {full_name}: {exc}"
        ) from exc
    if not isinstance(branch_info, dict):
        return ProtectionReport(
            False, "missing_default_branch", key, checked_at, default_branch=default_branch,
            target_branch=target_branch,
            reason=f"default branch {default_branch!r} was not found",
        )
    default_head_sha = str(((branch_info.get("commit") or {}).get("sha")) or "")
    if not default_head_sha:
        return ProtectionReport(
            False, "empty_default_branch", key, checked_at, default_branch=default_branch,
            target_branch=target_branch,
            reason=f"default branch {default_branch!r} has no head commit SHA",
        )

    # Target branch check: must NOT already exist on initial push, and must not hit creation lock.
    q_target = quote(target_branch, safe="")
    try:
        existing_target = await client.get_json(f"{repo_path}/branches/{q_target}", allow=(404,))
    except GitHubError as exc:
        raise ProtectionError(
            f"failed checking target branch {target_branch!r} on {full_name}: {exc}"
        ) from exc
    if existing_target is not None:
        return ProtectionReport(
            False, "target_exists", key, checked_at, default_branch=default_branch,
            default_head_sha=default_head_sha, target_branch=target_branch, target_exists=True,
            reason=f"remote target branch {target_branch!r} already exists",
        )

    tr_status, tr_data, tr_msg = await _fetch_optional(
        client, f"{repo_path}/rules/branches/{q_target}"
    )
    target_rules = tr_data if tr_status == 200 and isinstance(tr_data, list) else []
    if _target_branch_blocked_by_rules(target_rules):
        return ProtectionReport(
            False, "target_rule_blocked", key, checked_at, default_branch=default_branch,
            default_head_sha=default_head_sha, target_branch=target_branch,
            target_rules=target_rules,
            reason=f"target branch {target_branch!r} is blocked by a repository ruleset",
        )

    # Live branch protection + rulesets (incl. org parents) inspection (never cached DB flag).
    prot_status, prot_data, prot_msg = await _fetch_optional(
        client, f"{repo_path}/branches/{q_def}/protection"
    )
    br_status, br_data, br_msg = await _fetch_optional(
        client, f"{repo_path}/rules/branches/{q_def}"
    )
    rs_status, rs_data, rs_msg = await _fetch_optional(
        client, f"{repo_path}/rulesets?includes_parents=true"
    )

    classic = prot_data if prot_status == 200 and isinstance(prot_data, dict) else None
    branch_rules = br_data if br_status == 200 and isinstance(br_data, list) else []
    raw_rulesets = rs_data if rs_status == 200 and isinstance(rs_data, list) else []
    repo_rulesets: list[dict[str, Any]] = []
    detail_forbidden_msg = ""
    for rs in raw_rulesets:
        if not isinstance(rs, dict):
            continue
        item = dict(rs)
        if _ruleset_targets_default(item, default_branch) and not isinstance(
            item.get("rules"), list
        ) and item.get("id") is not None:
            ds_status, ds_data, ds_msg = await _fetch_optional(
                client, f"{repo_path}/rulesets/{item['id']}"
            )
            if ds_status == 200 and isinstance(ds_data, dict):
                item = ds_data
            elif ds_status == 403 and not detail_forbidden_msg:
                detail_forbidden_msg = ds_msg or "HTTP 403 querying ruleset details"
        repo_rulesets.append(item)

    if classic is not None:
        allow_fp = classic.get("allow_force_pushes")
        allow_del = classic.get("allow_deletions")
        if isinstance(allow_fp, dict) and allow_fp.get("enabled") is True:
            return ProtectionReport(
                False, "weak_protection", key, checked_at, default_branch=default_branch,
                default_head_sha=default_head_sha, target_branch=target_branch,
                default_protected=False, classic_protection=classic,
                reason="default branch classic protection allows force pushes",
            )
        if isinstance(allow_del, dict) and allow_del.get("enabled") is True:
            return ProtectionReport(
                False, "weak_protection", key, checked_at, default_branch=default_branch,
                default_head_sha=default_head_sha, target_branch=target_branch,
                default_protected=False, classic_protection=classic,
                reason="default branch classic protection allows branch deletion",
            )

    default_protected = bool(
        classic is not None
        or _rules_protect_branch(branch_rules)
        or _rulesets_active_for_default(repo_rulesets, default_branch)
    )

    if req_prot and not default_protected:
        # Private repos on lower GitHub plans often return 403 on protection/rulesets.
        forbidden = [s for s in (prot_status, br_status, rs_status, tr_status) if s == 403]
        waiver_ok = (
            bool(repo.get("private"))
            and _has_audited_unprotected_waiver(db, key)
        )
        if waiver_ok:
            return ProtectionReport(
                True, "waived_unprotected_private", key, checked_at,
                default_branch=default_branch, default_head_sha=default_head_sha,
                target_branch=target_branch, default_protected=False,
                classic_protection=classic, branch_rules=branch_rules,
                repo_rulesets=repo_rulesets, target_rules=target_rules,
                waiver_used=True,
                reason="explicit audited waiver allows unprotected private default branch",
            )
        if forbidden or detail_forbidden_msg:
            detail = (
                prot_msg or br_msg or rs_msg or detail_forbidden_msg or tr_msg or "HTTP 403"
            )
            return ProtectionReport(
                False, "protection_inaccessible", key, checked_at,
                default_branch=default_branch, default_head_sha=default_head_sha,
                target_branch=target_branch, default_protected=False,
                branch_rules=branch_rules, repo_rulesets=repo_rulesets,
                reason=f"cannot establish default branch protection ({detail})",
            )
        return ProtectionReport(
            False, "unprotected_default_branch", key, checked_at,
            default_branch=default_branch, default_head_sha=default_head_sha,
            target_branch=target_branch, default_protected=False,
            classic_protection=classic, branch_rules=branch_rules,
            repo_rulesets=repo_rulesets, target_rules=target_rules,
            reason=f"default branch {default_branch!r} is not protected",
        )

    return ProtectionReport(
        True, "protected" if default_protected else "protection_not_required", key,
        checked_at, default_branch=default_branch, default_head_sha=default_head_sha,
        target_branch=target_branch, default_protected=default_protected,
        classic_protection=classic, branch_rules=branch_rules,
        repo_rulesets=repo_rulesets, target_rules=target_rules,
        reason="live branch protection verified",
    )
