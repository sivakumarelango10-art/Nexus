"""Idea generation, deterministic scoring, name checks and private-repository creation."""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.ai.models import AIRequest
from nexus.ai.router import AIRouter
from nexus.ai.structured import generate_json
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.creator.templates import TEMPLATES, IdeaText, render
from nexus.db.models import Approval, ProjectIdea, Repository
from nexus.db.session import Database
from nexus.github.client import GitHubClient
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
    with db.session() as s:
        taken = s.scalars(select(Repository.id).where(
            Repository.full_name == f"{owner}/{name}")).first()
    if taken is not None:
        return False
    return await reader.get_json(f"/repos/{owner}/{name}", allow=(404,)) is None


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
    """The content hash the owner approved for this repository, if the approval pinned one
    (rejects expired approvals cleanly)."""
    now = datetime.now(UTC)
    with db.session() as s:
        if claimed_approval_id is not None:
            row = s.scalars(select(Approval).where(
                Approval.id == claimed_approval_id,
                Approval.kind == "create_repo", Approval.repository == full.lower(),
                Approval.pin == name, Approval.status.in_(("approved", "executing")),
                Approval.expires_at >= now,
            )).first()
        else:
            row = s.scalars(select(Approval).where(
                Approval.kind == "create_repo", Approval.repository == full.lower(),
                Approval.pin == name, Approval.status == "approved",
                Approval.expires_at >= now,
            ).order_by(Approval.id.desc())).first()
        value = (row.details or {}).get("manifest_sha256") if row is not None else None
    return str(value) if value else None


def best_idea(db: Database, min_score: float = 3.0) -> int | None:
    with db.session() as s:
        row = s.scalars(select(ProjectIdea).where(
            ProjectIdea.status == "proposed", ProjectIdea.score >= min_score).order_by(
            ProjectIdea.score.desc(), ProjectIdea.id)).first()
        return row.id if row else None


async def create_project(db: Database, idea_id: int, *, writer: GitHubWriter,
                         reader: GitHubClient,
                         claimed_approval_id: int | None = None) -> str:
    """Create a private repository from a stored idea and commit the starter template."""
    policy: WritePolicy = writer.policy
    policy.check_stop()
    owner = policy.settings.github_owner
    with db.session() as s:
        row = s.get(ProjectIdea, idea_id)
        if row is None or row.status != "proposed":
            raise CreatorError(f"idea {idea_id} is not a proposed idea")
        scored = score_idea({**row.payload, "name": row.name, "template": row.template}, [])
    full = f"{owner}/{scored.idea.name}"
    rendered = render(scored.template, scored.idea)
    try:
        policy.check_new_repo(scored.idea.name, private=True)
        # before any GitHub write: the content must be what the owner approved
        pinned = _approved_manifest(
            db, full, scored.idea.name, claimed_approval_id=claimed_approval_id
        )
        if pinned is not None and pinned != manifest_sha256(rendered):
            raise PolicyViolation(f"the starter files for {full} changed after approval "
                                  "(content hash differs); ask for a new approval")
        if not await name_available(reader, db, owner, scored.idea.name):
            raise CreatorError(f"{full} already exists")
        await writer.create_private_repository(
            scored.idea.name, scored.idea.title, claimed_approval_id=claimed_approval_id
        )
        head = None
        for _ in range(10):
            head = await writer.ref_sha(full, "main")
            if head:
                break
        if not head:
            raise CreatorError("new repository has no main branch")
        files: dict[str, str | None] = dict(rendered)
        await writer.commit_files(full, "main", "main", head, files,
                                  "chore: starter project scaffolded by NEXUS AI")
    except (CreatorError, PolicyViolation) as exc:
        with db.session() as s:
            row2 = s.get(ProjectIdea, idea_id)
            if row2 is not None and isinstance(exc, CreatorError):
                row2.status, row2.error = "rejected", str(exc)
        raise
    with db.session() as s:
        row3 = s.get(ProjectIdea, idea_id)
        if row3 is not None:
            row3.status, row3.repo_full_name = "created", full
        audit.append(s, ACTOR, "project.created", full, {
            "idea_id": idea_id, "template": scored.template,
            "manifest_sha256": manifest_sha256(rendered), "files": len(rendered)})
    return full
