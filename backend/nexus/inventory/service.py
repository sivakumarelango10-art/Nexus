"""Discovery run orchestration: list → upsert → classify → missing detection → enrichment."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select

from nexus import audit
from nexus.db.models import DiscoveryRun, Repository, RepositoryLanguage
from nexus.db.session import Database
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted
from nexus.github.discovery import (
    ENRICH_CALLS_PER_REPO,
    RepoSnapshot,
    enrich_repository,
    list_repositories,
)
from nexus.intelligence.categorize import (
    Classification,
    categorize,
    classify_operational,
)

log = logging.getLogger(__name__)
ACTOR = "inventory"


class OwnerMismatch(RuntimeError):
    pass


@dataclass
class DiscoverySummary:
    run_id: int
    status: str
    auth_mode: str
    scope: str
    login: str | None
    repos_seen: int
    repos_new: int
    repos_missing: int
    repos_enriched: int
    repos_pending_enrichment: int
    api_calls: int
    rate_limit_remaining: int | None
    error: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _apply_snapshot(repo: Repository, snap: RepoSnapshot, owner: str, now: datetime) -> None:
    repo.full_name = snap.full_name
    repo.name = snap.name
    repo.owner = snap.owner
    repo.html_url = snap.html_url
    repo.description = snap.description
    repo.homepage = snap.homepage
    repo.topics = snap.topics
    repo.visibility = snap.visibility
    repo.is_private = snap.is_private
    repo.is_fork = snap.is_fork
    repo.is_archived = snap.is_archived
    repo.is_disabled = snap.is_disabled
    repo.is_template = snap.is_template
    if repo.default_branch != snap.default_branch:
        repo.enrichment_status = "pending"
    repo.default_branch = snap.default_branch
    repo.primary_language = snap.primary_language
    repo.size_kb = snap.size_kb
    repo.stargazers = snap.stargazers
    repo.raw_open_issues_count = snap.raw_open_issues_count
    repo.open_issues = (
        max(snap.raw_open_issues_count - repo.open_pr_count, 0)
        if repo.open_pr_count is not None
        else None
    )
    if repo.pushed_at != snap.pushed_at and repo.enrichment_status == "complete":
        repo.enrichment_status = "stale"
    repo.pushed_at = snap.pushed_at
    repo.github_created_at = snap.created_at
    repo.github_updated_at = snap.updated_at
    # Permissions are only overwritten when this scope can see them.
    if snap.can_push is not None:
        repo.can_push = snap.can_push
        repo.can_admin = snap.can_admin
    effective = snap if snap.can_push is not None else _with_known_perms(snap, repo)
    cat = categorize(
        snap, {lang.language: lang.bytes for lang in repo.languages}, repo.stack_signals
    )
    _set_category(repo, cat)
    op = classify_operational(effective, owner, now)
    repo.operational_class, repo.operational_reasons = op.value, op.reasons
    repo.access_status = "accessible"
    repo.last_seen_at = now


def _set_category(repo: Repository, cat: Classification) -> None:
    repo.category = cat.value
    repo.category_confidence = cat.confidence
    repo.category_reasons = cat.reasons
    repo.category_tags = cat.tags


def _with_known_perms(snap: RepoSnapshot, repo: Repository) -> RepoSnapshot:
    """Anonymous scope: reuse permissions learned by an earlier authenticated run, if any."""
    if repo.can_push is None:
        return snap
    data = asdict(snap)
    data.update(can_push=repo.can_push, can_admin=repo.can_admin)
    return RepoSnapshot(**data)


async def run_discovery(
    db: Database,
    client: GitHubClient,
    owner: str,
    *,
    enrich: bool = True,
    max_enrich: int | None = None,
    rate_reserve: int = 10,
) -> DiscoverySummary:
    authenticated = client.credential.authenticated
    scope = "authenticated_all" if authenticated else "public_only"
    with db.session() as s:
        run = DiscoveryRun(auth_mode=client.credential.mode.value, scope=scope)
        s.add(run)
        s.flush()
        run_id = run.id
        audit.append(s, ACTOR, "discovery.started", owner,
                     {"run_id": run_id, "auth_mode": run.auth_mode, "scope": scope})

    login: str | None = None
    error: str | None = None
    status = "succeeded"
    counts = {"seen": 0, "new": 0, "missing": 0, "enriched": 0, "pending": 0}
    try:
        login = await client.authenticated_login()
        if authenticated and (login or "").lower() != owner.lower():
            raise OwnerMismatch(
                f"authenticated as {login!r} but NEXUS_GITHUB_OWNER is {owner!r}; aborting"
            )
        snapshots = await list_repositories(client, owner)
        now = datetime.now(UTC)
        _sync(db, snapshots, owner, scope, run_id, now, counts)
        if enrich:
            await _enrich(db, client, max_enrich, rate_reserve, counts)
    except (OwnerMismatch, GitHubError) as exc:
        status = "partial" if isinstance(exc, RateLimitExhausted) and counts["seen"] else "failed"
        error = str(exc)
        log.error("discovery %s: %s", status, error)
    except BaseException as exc:  # cancelled, interrupted or a bug: never leave it "running"
        _close_run(db, run_id, owner, f"stopped by {exc.__class__.__name__}: {exc}"[:500])
        raise

    with db.session() as s:
        counts["pending"] = len(
            s.scalars(
                select(Repository.id).where(
                    Repository.access_status == "accessible",
                    or_(Repository.enrichment_status != "complete",
                        Repository.stack_signals.is_(None)),
                )
            ).all()
        )
        run = s.get(DiscoveryRun, run_id)
        if run is None:  # pragma: no cover - row was created above
            raise RuntimeError(f"discovery run {run_id} vanished")
        run.finished_at = datetime.now(UTC)
        run.status = status
        run.login = login
        run.repos_seen = counts["seen"]
        run.repos_new = counts["new"]
        run.repos_missing = counts["missing"]
        run.repos_enriched = counts["enriched"]
        run.api_calls = client.calls
        run.rate_limit_remaining = client.rate.remaining
        run.error = error
        audit.append(s, ACTOR, "discovery.finished", owner,
                     {"run_id": run_id, "status": status, **counts, "error": error})

    return DiscoverySummary(
        run_id=run_id, status=status, auth_mode=client.credential.mode.value, scope=scope,
        login=login, repos_seen=counts["seen"], repos_new=counts["new"],
        repos_missing=counts["missing"], repos_enriched=counts["enriched"],
        repos_pending_enrichment=counts["pending"], api_calls=client.calls,
        rate_limit_remaining=client.rate.remaining, error=error,
    )


ABANDONED_AFTER = timedelta(hours=3)  # a full discovery takes minutes; rate limits end it early


def _close_run(db: Database, run_id: int, owner: str, error: str) -> None:
    with db.session() as s:
        run = s.get(DiscoveryRun, run_id)
        if run is None or run.status != "running":
            return
        run.status, run.finished_at, run.error = "interrupted", datetime.now(UTC), error
        audit.append(s, ACTOR, "discovery.interrupted", owner, {"run_id": run_id, "error": error})


def close_abandoned_runs(db: Database, owner: str, now: datetime | None = None) -> list[int]:
    """Discovery runs still "running" long after any real run would have ended belong to a
    process that was killed (shutdown, crash). Mark them interrupted so history never shows a
    run in progress forever. Called by the cycle health check."""
    now = now or datetime.now(UTC)
    cutoff = now - ABANDONED_AFTER
    with db.session() as s:
        ids = list(s.scalars(select(DiscoveryRun.id).where(
            DiscoveryRun.status == "running", DiscoveryRun.started_at < cutoff)))
    for run_id in ids:
        _close_run(db, run_id, owner, "the discovery process ended without finishing "
                   "(Windows shutdown or restart, crash, or the process was killed)")
    return ids


def _sync(db: Database, snapshots: list[RepoSnapshot], owner: str, scope: str, run_id: int,
          now: datetime, counts: dict[str, int]) -> None:
    seen_ids = {snap.id for snap in snapshots}
    with db.session() as s:
        for snap in snapshots:
            repo = s.get(Repository, snap.id)
            if repo is None:
                # Populate fully before adding: audit.append queries and would autoflush.
                repo = Repository(id=snap.id, first_seen_at=now, enrichment_status="pending",
                                  languages=[])
                _apply_snapshot(repo, snap, owner, now)
                s.add(repo)
                counts["new"] += 1
                audit.append(s, ACTOR, "repository.discovered", snap.full_name,
                             {"run_id": run_id, "visibility": snap.visibility})
                continue
            if repo.access_status == "missing":
                audit.append(s, ACTOR, "repository.reappeared", snap.full_name, {"run_id": run_id})
            _apply_snapshot(repo, snap, owner, now)
        counts["seen"] = len(snapshots)

        # Missing detection, limited to what this scope can observe.
        candidates = select(Repository).where(Repository.access_status == "accessible")
        if scope == "public_only":
            candidates = candidates.where(
                Repository.is_private.is_(False), func.lower(Repository.owner) == owner.lower()
            )
        for repo in s.scalars(candidates):
            if repo.id not in seen_ids:
                repo.access_status = "missing"
                counts["missing"] += 1
                audit.append(s, ACTOR, "repository.missing", repo.full_name,
                             {"run_id": run_id, "scope": scope})


async def _enrich(db: Database, client: GitHubClient, max_enrich: int | None, reserve: int,
                  counts: dict[str, int]) -> None:
    with db.session() as s:
        # Never-enriched first, then stale, then oldest enrichment.
        queue = s.scalars(
            select(Repository).where(Repository.access_status == "accessible")
        ).all()
        order = {"pending": 0, "failed": 1, "stale": 2, "complete": 3}
        queue = sorted(
            queue,
            key=lambda r: (order.get(r.enrichment_status, 0),
                           r.enriched_at or datetime.min.replace(tzinfo=UTC)),
        )
        targets = [
            (r.id, RepoSnapshot.from_api(_snapshot_dict(r)))
            for r in queue if needs_enrichment(r)
        ]
    if max_enrich is not None:
        targets = targets[:max_enrich]

    for repo_id, snap in targets:
        remaining = client.rate.remaining
        if remaining is not None and remaining - ENRICH_CALLS_PER_REPO < reserve:
            log.warning("rate budget reached (%s left); deferring remaining enrichment", remaining)
            break
        try:
            data = await enrich_repository(client, snap)
        except RateLimitExhausted:
            raise
        except GitHubError as exc:
            log.warning("enrichment failed for %s: %s", snap.full_name, exc)
            with db.session() as s:
                repo = s.get(Repository, repo_id)
                if repo is not None:
                    repo.enrichment_status = "failed"
            continue
        with db.session() as s:
            repo = s.get(Repository, repo_id)
            if repo is None:
                continue
            repo.languages = [
                RepositoryLanguage(language=lang, bytes=size)
                for lang, size in sorted(data.languages.items())
            ]
            repo.open_pr_count = data.open_pr_count
            repo.branch_count = data.branch_count
            repo.workflow_count = data.workflow_count
            repo.stack_signals = data.stack_signals
            repo.default_branch_protected = data.default_branch_protected
            repo.last_commit_sha = data.last_commit_sha
            repo.last_commit_at = data.last_commit_at
            repo.last_commit_message = data.last_commit_message
            if data.open_pr_count is not None:
                repo.open_issues = max(repo.raw_open_issues_count - data.open_pr_count, 0)
            cat = categorize(snap, data.languages, data.stack_signals)
            _set_category(repo, cat)
            repo.enrichment_status = "complete"
            repo.enriched_at = datetime.now(UTC)
            counts["enriched"] += 1


def needs_enrichment(repo: Repository) -> bool:
    """Not complete, or complete from before stack scanning existed."""
    return repo.enrichment_status != "complete" or repo.stack_signals is None


def _snapshot_dict(r: Repository) -> dict[str, object]:
    """Rebuild the minimal API-shaped dict needed for enrichment and re-categorisation."""
    return {
        "id": r.id, "full_name": r.full_name, "name": r.name, "owner": {"login": r.owner},
        "html_url": r.html_url, "description": r.description, "homepage": r.homepage,
        "topics": r.topics, "visibility": r.visibility, "private": r.is_private,
        "fork": r.is_fork, "archived": r.is_archived, "disabled": r.is_disabled,
        "default_branch": r.default_branch, "language": r.primary_language,
        "size": r.size_kb, "stargazers_count": r.stargazers,
        "open_issues_count": r.raw_open_issues_count,
    }
