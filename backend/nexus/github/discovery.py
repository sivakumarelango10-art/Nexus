"""Repository listing and per-repository enrichment (read-only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

from nexus.github.client import GitHubClient

ENRICH_CALLS_PER_REPO = 5


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class RepoSnapshot:
    """Normalised view of one repository from the listing endpoint."""

    id: int
    full_name: str
    name: str
    owner: str
    html_url: str
    description: str | None
    homepage: str | None
    topics: list[str]
    visibility: str
    is_private: bool
    is_fork: bool
    is_archived: bool
    is_disabled: bool
    is_template: bool
    default_branch: str | None
    primary_language: str | None
    size_kb: int
    stargazers: int
    raw_open_issues_count: int
    pushed_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    can_push: bool | None
    can_admin: bool | None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> RepoSnapshot:
        perms = raw.get("permissions")
        private = bool(raw.get("private", False))
        return cls(
            id=int(raw["id"]),
            full_name=str(raw["full_name"]),
            name=str(raw["name"]),
            owner=str(raw["owner"]["login"]),
            html_url=str(raw["html_url"]),
            description=raw.get("description"),
            homepage=raw.get("homepage") or None,
            topics=list(raw.get("topics") or []),
            visibility=str(raw.get("visibility") or ("private" if private else "public")),
            is_private=private,
            is_fork=bool(raw.get("fork", False)),
            is_archived=bool(raw.get("archived", False)),
            is_disabled=bool(raw.get("disabled", False)),
            is_template=bool(raw.get("is_template", False)),
            default_branch=raw.get("default_branch"),
            primary_language=raw.get("language"),
            size_kb=int(raw.get("size") or 0),
            stargazers=int(raw.get("stargazers_count") or 0),
            raw_open_issues_count=int(raw.get("open_issues_count") or 0),
            pushed_at=parse_ts(raw.get("pushed_at")),
            created_at=parse_ts(raw.get("created_at")),
            updated_at=parse_ts(raw.get("updated_at")),
            can_push=bool(perms.get("push")) if isinstance(perms, dict) else None,
            can_admin=bool(perms.get("admin")) if isinstance(perms, dict) else None,
        )


@dataclass
class Enrichment:
    languages: dict[str, int] = field(default_factory=dict)
    open_pr_count: int | None = None
    branch_count: int | None = None
    workflow_count: int | None = None
    default_branch_protected: bool | None = None
    last_commit_sha: str | None = None
    last_commit_at: datetime | None = None
    last_commit_message: str | None = None
    empty: bool = False


async def list_repositories(client: GitHubClient, owner: str) -> list[RepoSnapshot]:
    if client.credential.authenticated:
        raw = await client.paginate(
            "/user/repos",
            {"affiliation": "owner,collaborator,organization_member", "sort": "full_name"},
        )
    else:
        raw = await client.paginate(
            f"/users/{quote(owner, safe='')}/repos", {"type": "owner", "sort": "full_name"}
        )
    # De-duplicate defensively (the API can repeat items if repos change mid-pagination).
    seen: dict[int, RepoSnapshot] = {}
    for item in raw:
        snap = RepoSnapshot.from_api(item)
        seen[snap.id] = snap
    return sorted(seen.values(), key=lambda s: s.full_name.lower())


async def enrich_repository(client: GitHubClient, snap: RepoSnapshot) -> Enrichment:
    base = f"/repos/{quote(snap.owner, safe='')}/{quote(snap.name, safe='')}"
    result = Enrichment()

    languages = await client.get_json(f"{base}/languages", allow=(404,))
    if isinstance(languages, dict):
        result.languages = {str(k): int(v) for k, v in languages.items()}

    if snap.default_branch:
        branch = await client.get_json(
            f"{base}/branches/{quote(snap.default_branch, safe='')}", allow=(404, 409)
        )
        if branch is None:
            result.empty = True
        else:
            result.default_branch_protected = bool(branch.get("protected", False))
            commit = branch.get("commit") or {}
            result.last_commit_sha = commit.get("sha")
            inner = commit.get("commit") or {}
            committer = inner.get("committer") or inner.get("author") or {}
            result.last_commit_at = parse_ts(committer.get("date"))
            message = (inner.get("message") or "").splitlines()
            result.last_commit_message = message[0][:300] if message else None

    result.branch_count = 0 if result.empty else await client.count(f"{base}/branches")
    result.open_pr_count = await client.count(f"{base}/pulls", {"state": "open"})

    workflows = await client.get_json(
        f"{base}/actions/workflows", {"per_page": 1}, allow=(403, 404, 409)
    )
    if isinstance(workflows, dict):
        result.workflow_count = int(workflows.get("total_count", 0))
    return result
