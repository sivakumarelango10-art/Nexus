"""Idea generation, deterministic scoring, name checks and private-repository creation."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select

from nexus import audit
from nexus.ai.models import AIRequest
from nexus.ai.router import AIRouter
from nexus.ai.structured import generate_json
from nexus.autonomy import approvals
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.creator.templates import TEMPLATES, IdeaText, render
from nexus.db.models import Approval, OperationIntent, ProjectIdea, Repository
from nexus.db.session import Database
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted
from nexus.github.writer import GitHubWriter

log = logging.getLogger(__name__)
ACTOR = "creator"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,38}[a-z0-9]$")
SYSTEM = ("You propose small, genuinely useful software projects a solo developer can build in "
          "2-6 weeks. Prefer ideas that complement (not duplicate) the existing portfolio.")


class CreatorError(RuntimeError):
    pass


@dataclass
class ScoredIdea:
    idea: IdeaText
    template: str
    score: float
    reasons: list[str]
    raw: dict[str, Any]


def _tokens(text: str) -> set[str]:
    parts = re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower())
    return {p for p in parts if len(p) > 2}


def _clamp(value: Any, lo: int = 1, hi: int = 5) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return lo


def normalise_name(value: Any) -> str:
    """Models often write kebab-case names with typographic dashes (U+2011, U+2013). Fold only
    those to the ASCII hyphen; spaces, underscores and anything else outside [a-z0-9-] still
    fail validation."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return "".join("-" if unicodedata.category(ch) == "Pd" else ch for ch in text)


def score_idea(raw: dict[str, Any], portfolio: list[str]) -> ScoredIdea:
    name = normalise_name(raw.get("name", ""))
    if not NAME_RE.match(name) or "--" in name:
        raise CreatorError(f"invalid repository name {name!r}")
    template = str(raw.get("template", "python-cli"))
    if template not in TEMPLATES:
        template = "python-cli"
    idea = IdeaText(
        name=name, title=str(raw.get("title", name))[:100],
        problem=str(raw.get("problem", ""))[:600], audience=str(raw.get("audience", ""))[:200],
        features=tuple(str(x) for x in raw.get("features", []) if isinstance(x, str))[:8],
        roadmap=tuple(str(x) for x in raw.get("roadmap", []) if isinstance(x, str))[:12])
    usefulness, novelty = _clamp(raw.get("usefulness")), _clamp(raw.get("novelty"))
    fit, difficulty = _clamp(raw.get("portfolio_fit")), _clamp(raw.get("difficulty"))
    score = usefulness * 0.35 + novelty * 0.25 + fit * 0.25 + (6 - difficulty) * 0.15
    reasons = [f"usefulness {usefulness}, novelty {novelty}, fit {fit}, difficulty {difficulty}"]
    mine = _tokens(f"{name} {idea.title}")
    overlap = max((len(mine & _tokens(p)) / max(1, len(mine | _tokens(p))) for p in portfolio),
                  default=0.0)
    if overlap >= 0.5:
        score -= 2.0
        reasons.append(f"overlaps an existing repository ({overlap:.0%})")
    if not idea.problem or len(idea.features) < 2:
        score -= 1.0
        reasons.append("underspecified (problem/features)")
    return ScoredIdea(idea, template, round(score, 2), reasons, raw)


async def generate_ideas(router: AIRouter, db: Database, count: int = 5) -> list[int]:
    with db.session() as s:
        repos = list(s.scalars(select(Repository)))
        portfolio = [r.name for r in repos]  # all names: used locally for overlap scoring only
        public = [r.name for r in repos if not r.is_private]  # only these may reach a cloud model
        categories = sorted({r.category for r in repos})
    prompt = (
        f"Existing public repositories: {', '.join(public[:80])}.\n"
        f"Categories: {', '.join(categories)}.\n"
        f"Propose {count} NEW project ideas. Reply with JSON only: {{\"ideas\": [{{"
        '"name": "kebab-case-repo-name", "title": "...", "problem": "...", "audience": "...", '
        '"features": ["..."], "roadmap": ["milestone ..."], "template": '
        f'"one of {"|".join(TEMPLATES)}", "usefulness": 1-5, "novelty": 1-5, '
        '"portfolio_fit": 1-5, "difficulty": 1-5}]}'
    )
    data, _resp = await generate_json(
        router, AIRequest("project_ideas", prompt, system=SYSTEM, complexity="medium",
                          privacy="public", max_output_tokens=3000, temperature=0.7,
                          timeout_s=300), ("ideas",))
    raw_ideas = data.get("ideas")
    if not isinstance(raw_ideas, list):
        raise CreatorError("model returned no idea list")
    ids: list[int] = []
    with db.session() as s:
        for raw in raw_ideas[:count]:
            if not isinstance(raw, dict):
                continue
            try:
                scored = score_idea(raw, portfolio)
            except CreatorError as exc:
                log.info("idea skipped: %s", exc)
                continue
            row = ProjectIdea(name=scored.idea.name, title=scored.idea.title,
                              template=scored.template, payload=scored.raw, score=scored.score,
                              score_reasons=scored.reasons, roadmap=list(scored.idea.roadmap))
            s.add(row)
            s.flush()
            ids.append(row.id)
        audit.append(s, ACTOR, "ideas.generated", None, {"count": len(ids)})
    return ids


async def name_available(reader: GitHubClient, db: Database, owner: str, name: str) -> bool:
    target = f"{owner}/{name}".lower()
    with db.session() as s:
        taken = s.scalars(select(Repository.id).where(
            func.lower(Repository.full_name) == target)).first()
    if taken is not None:
        return False
    return await reader.get_json(
        f"/repos/{quote(owner)}/{quote(name)}", allow=(404,)
    ) is None


def request_creation(db: Database, settings: Settings, idea_id: int) -> int:
    """Ask the owner to approve creating a repository for this idea (pinned to its name)."""
    from nexus.autonomy import approvals
    from nexus.notify import Category, Event, Severity, notify

    with db.session() as s:
        row = s.get(ProjectIdea, idea_id)
        if row is None or row.status != "proposed":
            raise CreatorError(f"idea {idea_id} is not a proposed idea")
        name, title, template = row.name, row.title, row.template
        score, reasons = row.score, list(row.score_reasons or [])
        scored = score_idea({**row.payload, "name": row.name, "template": row.template}, [])
    files = render(scored.template, scored.idea)
    full = f"{settings.github_owner}/{name}"
    approval_id, created = approvals.request(db, approvals.ApprovalRequest(
        kind="create_repo", repository=full, pin=name, subject_id=idea_id,
        subject_key=f"idea:{idea_id}", title=f"Create private repository {name}",
        details={"title": title, "template": template, "score": score,
                 "score_reasons": reasons[:5], "visibility": "private",
                 "files": file_manifest(files), "manifest_sha256": manifest_sha256(files)}),
        ACTOR)
    if created:
        notify(db, settings, Event(
            Category.APPROVAL_REQUIRED, Severity.INFO, f"Approval needed: new project {name}",
            f"Approval #{approval_id}: create the private repository {full} ({title}).",
            source="creator", repository=full, dedupe_key=f"approval:{approval_id}",
            dedupe_minutes=60 * 24 * 30))
    return approval_id


def file_manifest(files: dict[str, str]) -> list[dict[str, Any]]:
    """What the owner approves: every path with its size and SHA-256 (UTF-8 bytes)."""
    return [{"path": path, "bytes": len(text.encode("utf-8")),
             "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
            for path, text in sorted(files.items())]


def manifest_sha256(files: dict[str, str]) -> str:
    """One hash over the sorted `path sha256` lines: pins the exact starter content."""
    lines = "\n".join(f"{f['path']} {f['sha256']}" for f in file_manifest(files))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def _approved_manifest(db: Database, full: str, name: str, *,
                       claimed_approval_id: int | None = None) -> str | None:
    """Content hash approved for this claimed repo (rejects expired or unclaimed)."""
    if claimed_approval_id is None:
        return None
    now = datetime.now(UTC)
    with db.session() as s:
        row = s.scalars(select(Approval).where(
            Approval.id == claimed_approval_id,
            Approval.kind == "create_repo",
            Approval.repository == full.lower(),
            Approval.pin == name,
            Approval.status == "executing",
            Approval.claimed_at.is_not(None),
            Approval.expires_at >= now,
        )).first()
        value = (row.details or {}).get("manifest_sha256") if row is not None else None
    return str(value) if value else None


def best_idea(db: Database, min_score: float = 3.0) -> int | None:
    with db.session() as s:
        row = s.scalars(select(ProjectIdea).where(
            ProjectIdea.status == "proposed", ProjectIdea.score >= min_score).order_by(
            ProjectIdea.score.desc(), ProjectIdea.id)).first()
        return row.id if row else None


def _has_other_unresolved_intent(
    db: Database, full_name: str, *, exclude_operation_id: str | None = None
) -> bool:
    key = full_name.strip().lower()
    with db.session() as s:
        q = select(OperationIntent.id).where(
            func.lower(OperationIntent.repository) == key,
            OperationIntent.status.in_(
                ("pending", "executing", "uncertain", "reconciliation_required")
            ),
        )
        if exclude_operation_id is not None:
            q = q.where(OperationIntent.operation_id != exclude_operation_id)
        return s.scalars(q.limit(1)).first() is not None


def _update_create_checkpoint(
    db: Database,
    operation_id: str,
    *,
    branch: str | None = None,
    base_sha: str | None = None,
    payload_patch: dict[str, Any] | None = None,
    result_patch: dict[str, Any] | None = None,
) -> None:
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is None:
            return
        if branch is not None:
            intent.branch = branch
        if base_sha is not None:
            intent.base_sha = base_sha
            intent.parent_sha = base_sha
        if payload_patch:
            intent.payload = {**dict(intent.payload or {}), **payload_patch}
        if result_patch:
            intent.result = {**dict(intent.result or {}), **result_patch}


def _record_create_uncertain(
    db: Database,
    operation_id: str,
    *,
    approval_id: int | None,
    full_name: str,
    idea_id: int,
    error: str,
    result: dict[str, Any] | None = None,
    status: str = "uncertain",
) -> None:
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is not None:
            intent.status = status
            intent.error = error[:2000]
            if result:
                intent.result = {**dict(intent.result or {}), **result}
        idea = s.get(ProjectIdea, idea_id)
        if idea is not None and idea.status == "proposed":
            # Never reject an idea when remote creation outcome is uncertain.
            idea.error = error[:2000]
        audit.append(s, ACTOR, "creator.uncertain", full_name, {
            "idea_id": idea_id,
            "operation_id": operation_id,
            "approval_id": approval_id,
            "intent_status": status,
            "error": error[:300],
            **(result or {}),
        })
        if approval_id is not None:
            approvals.mark_uncertain_in_session(s, approval_id, result, error=error)


def _record_create_failed(
    db: Database,
    operation_id: str,
    *,
    approval_id: int | None,
    error: str,
    idea_id: int | None = None,
    reject_idea: bool = False,
) -> None:
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is not None:
            intent.status = "failed"
            intent.error = error[:2000]
        if reject_idea and idea_id is not None:
            idea = s.get(ProjectIdea, idea_id)
            if idea is not None and idea.status == "proposed":
                idea.status = "rejected"
                idea.error = error[:2000]
        s.flush()
        if approval_id is not None:
            approvals.mark_executed_in_session(s, approval_id, error=error)


def _record_create_rate_limited(
    db: Database,
    operation_id: str,
    *,
    approval_id: int | None,
    full_name: str,
    pin: str,
    idea_id: int,
    error: str,
) -> None:
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is not None:
            intent.status = "failed"
            intent.error = f"rate_limited: {error}"[:2000]
        if approval_id is not None:
            approvals.requeue_rate_limited_in_session(
                s,
                approval_id,
                error,
                kind="create_repo",
                repository=full_name,
                pin=pin,
                subject_id=idea_id,
                operation_id=operation_id,
            )


def _verify_claimed_create_intent(
    db: Database,
    *,
    claimed_approval_id: int | None,
    operation_id: str | None,
    full_name: str,
    pin: str,
    idea_id: int,
) -> str:
    """Require an atomically claimed `executing` approval paired with an `executing` intent."""
    if claimed_approval_id is None:
        raise PolicyViolation(
            "creating a repository requires an atomically claimed approval "
            "(missing claimed_approval_id)"
        )
    now = datetime.now(UTC)
    with db.session() as s:
        ap = s.get(Approval, claimed_approval_id)
        if (
            ap is None
            or ap.kind != "create_repo"
            or ap.repository != full_name.lower()
            or ap.pin != pin
            or ap.subject_id != idea_id
            or ap.status != "executing"
            or not ap.decided_by
            or not ap.decided_by.strip()
            or ap.decided_at is None
            or ap.claimed_at is None
            or ap.expires_at < now
        ):
            raise PolicyViolation(
                f"approval #{claimed_approval_id} is not validly claimed for {full_name}"
            )
        q = select(OperationIntent).where(
            OperationIntent.approval_id == claimed_approval_id,
            OperationIntent.kind == "create_repo",
            func.lower(OperationIntent.repository) == full_name.lower(),
            OperationIntent.status == "executing",
        )
        if operation_id is not None:
            q = q.where(OperationIntent.operation_id == operation_id)
        intent = s.scalars(q.order_by(OperationIntent.id.desc())).first()
        if intent is None:
            raise PolicyViolation(
                f"create_repo approval #{claimed_approval_id} requires an active OperationIntent"
            )
        return intent.operation_id


async def create_project(
    db: Database,
    idea_id: int,
    *,
    writer: GitHubWriter,
    reader: GitHubClient,
    claimed_approval_id: int | None = None,
    operation_id: str | None = None,
) -> str:
    """Create a private repository from a stored idea via a claimed OperationIntent."""
    policy: WritePolicy = writer.policy
    if claimed_approval_id is None:
        raise PolicyViolation(
            "creating a repository requires an atomically claimed approval "
            "(missing claimed_approval_id)"
        )

    owner = policy.settings.github_owner
    repo_create_attempted = False
    repo_created = False
    default_branch = "main"
    head: str | None = None
    op_id: str | None = operation_id
    full = ""
    pin_name = ""

    def _finalize_early_failure(err: str, *, reject_idea: bool = False) -> None:
        target_op = op_id
        if target_op is None:
            with db.session() as s:
                ir = s.scalars(
                    select(OperationIntent)
                    .where(
                        OperationIntent.approval_id == claimed_approval_id,
                        OperationIntent.kind == "create_repo",
                        OperationIntent.status == "executing",
                    )
                    .order_by(OperationIntent.id.desc())
                ).first()
                target_op = ir.operation_id if ir is not None else None
        if target_op is not None:
            _record_create_failed(
                db,
                target_op,
                approval_id=claimed_approval_id,
                error=err,
                idea_id=idea_id,
                reject_idea=reject_idea,
            )

    try:
        with db.session() as s:
            row = s.get(ProjectIdea, idea_id)
            if row is None or row.status != "proposed":
                raise CreatorError(f"idea {idea_id} is not a proposed idea")
            scored = score_idea({**row.payload, "name": row.name, "template": row.template}, [])
        pin_name = scored.idea.name
        full = f"{owner}/{pin_name}"
        rendered = render(scored.template, scored.idea)
        manifest_hash = manifest_sha256(rendered)
        manifest_files = {f["path"]: str(f["sha256"]) for f in file_manifest(rendered)}

        op_id = _verify_claimed_create_intent(
            db,
            claimed_approval_id=claimed_approval_id,
            operation_id=operation_id,
            full_name=full,
            pin=pin_name,
            idea_id=idea_id,
        )

        policy.check_stop()
        policy.require_audit_intact()

        if _has_other_unresolved_intent(db, full, exclude_operation_id=op_id):
            raise PolicyViolation(
                f"unresolved remote operation exists for {full}; reconcile before continuing"
            )

        policy.check_new_repo(pin_name, private=True)
        # before any GitHub write: the content must match what the owner approved
        pinned = _approved_manifest(
            db, full, pin_name, claimed_approval_id=claimed_approval_id
        )
        if pinned is not None and pinned != manifest_hash:
            raise PolicyViolation(
                f"the starter files for {full} changed after approval "
                "(content hash differs); ask for a new approval"
            )
        _update_create_checkpoint(
            db,
            op_id,
            payload_patch={
                "idea_id": idea_id,
                "name": pin_name,
                "title": scored.idea.title,
                "template": scored.template,
                "manifest_sha256": manifest_hash,
                "file_hashes": manifest_files,
            },
            result_patch={"repository": full, "stage": "checking_availability"},
        )
        if not await name_available(reader, db, owner, pin_name):
            raise CreatorError(f"{full} already exists")

        _update_create_checkpoint(
            db,
            op_id,
            result_patch={"stage": "creating_repo", "repo_create_attempted": True},
        )
        repo_create_attempted = True
        created_repo = await writer.create_private_repository(
            pin_name, scored.idea.title, claimed_approval_id=claimed_approval_id
        )
        repo_created = True
        default_branch = str(created_repo.get("default_branch") or "main")
        _update_create_checkpoint(
            db,
            op_id,
            branch=default_branch,
            result_patch={
                "repository": full,
                "repo_created": True,
                "default_branch": default_branch,
                "stage": "repo_created",
            },
        )

        for attempt in range(10):
            policy.check_stop()
            head = await writer.ref_sha(full, default_branch)
            if head:
                break
            if attempt < 9:
                await asyncio.sleep(0.25)
        if not head:
            raise CreatorError("new repository has no main branch")

        _update_create_checkpoint(
            db,
            op_id,
            branch=default_branch,
            base_sha=head,
            result_patch={"base_sha": head, "stage": "scaffolding"},
        )
        files: dict[str, str | None] = dict(rendered)
        commit_res = await writer.commit_files(
            full,
            default_branch,
            default_branch,
            head,
            files,
            "chore: starter project scaffolded by NEXUS AI",
        )
        with db.session() as s:
            row3 = s.get(ProjectIdea, idea_id)
            if row3 is not None:
                row3.status, row3.repo_full_name, row3.error = "created", full, None
            audit_ev = audit.append(s, ACTOR, "project.created", full, {
                "idea_id": idea_id,
                "template": scored.template,
                "manifest_sha256": manifest_hash,
                "files": len(rendered),
                "commit_sha": commit_res.sha,
                "operation_id": op_id,
                "approval_id": claimed_approval_id,
            })
            intent_row = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == op_id)
            ).first()
            if intent_row is not None:
                intent_row.status = "succeeded"
                intent_row.branch = default_branch
                intent_row.base_sha = head
                intent_row.parent_sha = head
                intent_row.commit_sha = commit_res.sha
                intent_row.audit_event_id = audit_ev.id
                intent_row.error = None
                intent_row.result = {
                    "repository": full,
                    "branch": default_branch,
                    "base_sha": head,
                    "commit_sha": commit_res.sha,
                    "manifest_sha256": manifest_hash,
                    "repo_created": True,
                    "scaffolded": True,
                    "stage": "succeeded",
                }
            s.flush()
            approvals.mark_executed_in_session(
                s,
                claimed_approval_id,
                {
                    "repository": full,
                    "branch": default_branch,
                    "commit_sha": commit_res.sha,
                    "operation_id": op_id,
                },
            )
        return full
    except RateLimitExhausted as exc:
        if repo_created and op_id is not None:
            _record_create_uncertain(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                idea_id=idea_id,
                error=f"rate_limited after repository creation: {exc}",
                result={"repo_created": True, "default_branch": default_branch, "base_sha": head},
            )
        elif op_id is not None and pin_name:
            _record_create_rate_limited(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                pin=pin_name,
                idea_id=idea_id,
                error=str(exc),
            )
        else:
            _finalize_early_failure(f"rate_limited: {exc}")
        raise
    except PolicyViolation as exc:
        if repo_create_attempted and op_id is not None and full:
            _record_create_uncertain(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                idea_id=idea_id,
                error=f"interrupted by policy after create attempt ({exc})",
                result={
                    "repo_created": repo_created,
                    "default_branch": default_branch,
                    "base_sha": head,
                },
            )
        else:
            _finalize_early_failure(f"refused by policy: {exc}")
        raise
    except CreatorError as exc:
        if repo_create_attempted and op_id is not None and full:
            _record_create_uncertain(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                idea_id=idea_id,
                error=str(exc),
                result={
                    "repo_created": repo_created,
                    "default_branch": default_branch,
                    "base_sha": head,
                },
            )
        else:
            _finalize_early_failure(str(exc), reject_idea=op_id is not None and bool(full))
        raise
    except GitHubError as exc:
        if (repo_create_attempted or exc.status == 0 or exc.status >= 500) and op_id is not None \
                and full:
            _record_create_uncertain(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                idea_id=idea_id,
                error=f"uncertain create_repo after HTTP {exc.status}: {exc}",
                result={
                    "repo_created": repo_created,
                    "default_branch": default_branch,
                    "base_sha": head,
                },
            )
        else:
            _finalize_early_failure(f"GitHub HTTP {exc.status}: {exc}")
        raise
    except BaseException as exc:
        if repo_create_attempted and op_id is not None and full:
            _record_create_uncertain(
                db,
                op_id,
                approval_id=claimed_approval_id,
                full_name=full,
                idea_id=idea_id,
                error=f"interrupted create_repo ({exc.__class__.__name__}): {exc}",
                result={
                    "repo_created": repo_created,
                    "default_branch": default_branch,
                    "base_sha": head,
                },
            )
        else:
            _finalize_early_failure(
                f"create_repo failed before execution ({exc.__class__.__name__}): {exc}"
            )
        raise


def _persisted_create_outcome(
    db: Database,
    *,
    operation_id: str,
    approval_id: int,
    full_name: str,
    reason: str,
) -> dict[str, Any]:
    """Build an outcome whose top-level status reflects the persisted OperationIntent/Approval."""
    with db.session() as s:
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        ap = s.get(Approval, approval_id)
        intent_status = ir.status if ir is not None else None
        ap_status = ap.status if ap is not None else None
        commit_sha = ir.commit_sha if ir is not None else None
        repo_name = (ir.repository if ir is not None and ir.repository else full_name) or full_name

    if intent_status in ("uncertain", "reconciliation_required") or ap_status == "uncertain":
        status = "uncertain"
    elif intent_status == "failed" or ap_status == "failed":
        status = "failed"
    elif intent_status == "succeeded" and ap_status == "executed":
        status = "created"
    else:
        status = "uncertain"
    return {
        "status": status,
        "operation_id": operation_id,
        "approval_id": approval_id,
        "repository": repo_name,
        "intent_status": intent_status,
        "approval_status": ap_status,
        **({"commit_sha": commit_sha} if commit_sha else {}),
        "reasons": [reason],
    }


async def create_approved_project(
    settings: Settings,
    db: Database,
    idea_id: int,
    *,
    approval_id: int,
    writer: GitHubWriter,
    reader: GitHubClient,
) -> dict[str, Any]:
    """Unified crash-safe entry point for `create_repo` used by worker and CLI."""
    policy = WritePolicy(settings, db)
    policy.check_stop()
    policy.require_audit_intact()

    ap_row = approvals.get(db, approval_id)
    if ap_row is None:
        raise CreatorError(f"approval {approval_id} does not exist")
    if ap_row["status"] != "approved":
        return {"status": "skipped", "reason": f"approval is {ap_row['status']}"}

    with db.session() as s:
        row = s.get(ProjectIdea, idea_id)
        if row is None or row.status != "proposed":
            latest_ap = s.get(Approval, approval_id)
            if latest_ap is not None and latest_ap.status != "approved":
                return {"status": "skipped", "reason": f"approval is {latest_ap.status}"}
            raise CreatorError(f"idea {idea_id} is not a proposed idea")
        scored = score_idea({**row.payload, "name": row.name, "template": row.template}, [])
    owner = settings.github_owner
    full = f"{owner}/{scored.idea.name}"
    rendered = render(scored.template, scored.idea)
    manifest_hash = manifest_sha256(rendered)
    manifest_files = {f["path"]: str(f["sha256"]) for f in file_manifest(rendered)}

    with db.session() as s:
        active_intents = list(s.scalars(
            select(OperationIntent).where(
                func.lower(OperationIntent.repository) == full.lower(),
                OperationIntent.status.in_(
                    ("pending", "executing", "uncertain", "reconciliation_required")
                ),
            )
        ))
    if any(
        it.approval_id == approval_id and it.status == "executing"
        for it in active_intents
    ):
        return {"status": "skipped", "reason": "approval is already executing"}
    if active_intents:
        raise PolicyViolation(
            f"unresolved uncertain/executing remote operation exists for {full}; "
            "reconcile before any further remote write"
        )

    decision = policy.autonomy.global_operation("create_repo")
    if decision.permission == "deny":
        raise PolicyViolation(
            f"create_repo on {full} is not permitted: " + "; ".join(decision.reasons[-2:])
        )

    operation_id = uuid.uuid4().hex
    claimed = approvals.claim_atomic(
        db,
        approval_id,
        kind="create_repo",
        repository=full,
        pin=scored.idea.name,
        subject_id=idea_id,
        intent_operation_id=operation_id,
        intent_job_id=None,
        intent_policy_snapshot={
            "effective": decision.to_dict(),
            "manifest_sha256": manifest_hash,
        },
        intent_payload={
            "idea_id": idea_id,
            "name": scored.idea.name,
            "title": scored.idea.title,
            "template": scored.template,
            "manifest_sha256": manifest_hash,
            "file_hashes": manifest_files,
        },
    )
    if claimed is None:
        return {"status": "skipped", "reason": "approval already claimed, expired, or mismatched"}

    try:
        created_full = await create_project(
            db,
            idea_id,
            writer=writer,
            reader=reader,
            claimed_approval_id=approval_id,
            operation_id=operation_id,
        )
    except RateLimitExhausted as exc:
        out = _persisted_create_outcome(
            db, operation_id=operation_id, approval_id=approval_id,
            full_name=full, reason=str(exc),
        )
        if out["status"] == "uncertain":
            return out
        raise
    except (asyncio.CancelledError, KeyboardInterrupt, PolicyViolation, CreatorError) as exc:
        with db.session() as s:
            ir_chk = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == operation_id)
            ).first()
            still_executing = ir_chk is not None and ir_chk.status == "executing"
        if still_executing:
            _record_create_failed(
                db,
                operation_id,
                approval_id=approval_id,
                error=f"create_repo aborted before remote write ({exc.__class__.__name__})",
            )
        raise
    except GitHubError as exc:
        out = _persisted_create_outcome(
            db, operation_id=operation_id, approval_id=approval_id,
            full_name=full, reason=str(exc),
        )
        if out["status"] == "uncertain":
            return out
        raise
    except Exception as exc:
        with db.session() as s:
            ir_chk = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == operation_id)
            ).first()
            still_executing = ir_chk is not None and ir_chk.status == "executing"
        if still_executing:
            _record_create_failed(
                db,
                operation_id,
                approval_id=approval_id,
                error=f"create_repo failed before execution ({exc.__class__.__name__}): {exc}",
            )
        return _persisted_create_outcome(
            db,
            operation_id=operation_id,
            approval_id=approval_id,
            full_name=full,
            reason=f"{exc.__class__.__name__}: {exc}",
        )

    commit_sha: str | None = None
    with db.session() as s:
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if ir is not None:
            commit_sha = ir.commit_sha
    return {
        "status": "created",
        "repository": created_full,
        "commit_sha": commit_sha,
        "operation_id": operation_id,
        "approval_id": approval_id,
    }
