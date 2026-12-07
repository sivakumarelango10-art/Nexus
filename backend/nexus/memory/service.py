"""Long-term memory: remember, recall, correct and forget (docs/MEMORY_SYSTEM.md).

What is kept: repository architectures, verified bugs, successful and failed fixes, technology
decisions, user-approved instructions, agent execution history and repository policies.

Rules:
- Every entry has provenance (`source`, `source_ref`, every later `sources`) and timestamps.
- Text that contains a credential is refused, never stored (not even redacted).
- Identical content is stored once: a repeat only bumps `seen_count` and records the source.
  Close paraphrases (cosine >= 0.97 in the same repository and kind) count as repeats too.
- `architecture` and `policy` hold one current value per key: a newer one supersedes the old.
- A correction stores the corrected text as a new, user-approved entry and supersedes the old
  one; recall never returns superseded entries. Forgetting deletes the row (audit keeps only the
  id, kind, repository, hash and reason).
- Instructions and decisions come only from a person. Memory is context for agents: it never
  changes policy, which stays in `core/policy`.
- Recall for a repository sees only that repository's entries and global ones, so text from a
  private repository never reaches another repository's prompts.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.config import Settings
from nexus.db.models import MemoryEntry
from nexus.db.session import Database
from nexus.intelligence.coverage import ACTIONABLE
from nexus.intelligence.secrets_scan import RULES, is_placeholder
from nexus.memory.embeddings import Embedder, cosine, embedder_for, pack, unpack
from nexus.redaction import redact

log = logging.getLogger(__name__)

KINDS: dict[str, str] = {
    "architecture": "Repository architecture",
    "bug": "Verified bug",
    "fix": "Successful solution",
    "failed_fix": "Failed solution",
    "decision": "Technology decision",
    "instruction": "User-approved instruction",
    "execution": "Agent execution history",
    "policy": "Repository policy",
}
SINGLE_VALUED = frozenset({"architecture", "policy"})
PERSON_ONLY = frozenset({"instruction", "decision"})
KIND_WEIGHT = {"instruction": 1.0, "policy": 0.9, "failed_fix": 0.9, "fix": 0.85, "bug": 0.8,
               "decision": 0.8, "architecture": 0.75, "execution": 0.6}
NEAR_DUPLICATE = 0.97
MAX_CONTENT = 4000
_DB_PASSWORD = re.compile(r"://[^:\s/@]+:[^@\s/]{4,}@[^:/\s'\"]+")  # any URL scheme
_WORD = re.compile(r"[a-z0-9_]{2,}")
_STOP = frozenset({"the", "and", "for", "with", "this", "that", "from", "into", "are", "was",
                   "were", "has", "have", "not", "but", "its", "use", "uses", "used", "of",
                   "to", "in", "on", "at", "by", "an", "as", "be", "or", "is"})


class MemoryError(ValueError):
    """Invalid memory operation (unknown kind, empty text, missing reason…)."""


class SecretRefused(MemoryError):
    """The text contains a credential; nothing was stored."""


def contains_secret(text: str) -> str | None:
    """The name of the first credential rule the text matches, or None."""
    for name, pattern, _severity in RULES:
        if any(not is_placeholder(name, m.group(0)) for m in pattern.finditer(text)):
            return name
    if redact(text) != text:
        return "credential"
    if any(not is_placeholder("postgres-url-with-password", m.group(0))
           for m in _DB_PASSWORD.finditer(text)):
        return "url-password"
    return None


def _normal(text: str) -> str:
    return " ".join(text.split())


def content_hash(kind: str, repository: str | None, content: str) -> str:
    raw = f"{kind}|{(repository or '').lower()}|{_normal(content).lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Recalled:
    id: int
    kind: str
    repository: str | None
    title: str
    content: str
    source: str
    source_ref: str | None
    approved: bool
    created_at: datetime
    updated_at: datetime
    score: float
    reasons: dict[str, Any] = field(default_factory=dict)

    def line(self) -> str:
        when = self.updated_at.date().isoformat()
        origin = self.source_ref or self.source
        return f"[{self.kind} · {when} · {origin}] {self.title}: {self.content}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "repository": self.repository,
                "title": self.title, "content": self.content, "source": self.source,
                "source_ref": self.source_ref, "approved": self.approved,
                "created_at": self.created_at.isoformat(),
                "updated_at": self.updated_at.isoformat(), "score": round(self.score, 4),
                "reasons": self.reasons}


def entry_dict(e: MemoryEntry) -> dict[str, Any]:
    return {"id": e.id, "kind": e.kind, "repository": e.repository, "title": e.title,
            "content": e.content, "key": e.key, "source": e.source, "source_ref": e.source_ref,
            "sources": list(e.sources or []), "tags": list(e.tags or []),
            "approved": bool(e.approved), "seen_count": e.seen_count, "use_count": e.use_count,
            "embedded": e.embedding is not None, "embedding_model": e.embedding_model,
            "superseded_by": e.superseded_by, "correction_reason": e.correction_reason,
            "created_at": e.created_at.isoformat(), "updated_at": e.updated_at.isoformat(),
            "last_used_at": e.last_used_at.isoformat() if e.last_used_at else None}


# ------------------------------------------------------------------------------ remember
def remember(db: Database, *, kind: str, title: str, content: str, source: str,
             repository: str | None = None, source_ref: str | None = None,
             key: str | None = None, tags: Iterable[str] = (), approved: bool = False,
             embedder: Embedder | None = None, actor: str | None = None) -> tuple[int, bool]:
    """Store one entry, or fold it into the identical one. → (entry id, created)."""
    if kind not in KINDS:
        raise MemoryError(f"unknown memory kind {kind!r}; use one of {', '.join(KINDS)}")
    if kind in PERSON_ONLY and not (approved and source.startswith("user")):
        raise MemoryError(f"only a person can record a {kind}")
    title, content = _normal(title)[:200], _normal(content)[:MAX_CONTENT]
    if not content or not title:
        raise MemoryError("title and content are required")
    rule = contains_secret(f"{title}\n{content}")
    if rule:
        with db.session() as s:
            audit.append(s, actor or source, "memory.refused_secret", repository,
                         {"kind": kind, "rule": rule, "source_ref": source_ref})
        raise SecretRefused(f"not stored: the text contains a credential ({rule})")
    digest = content_hash(kind, repository, content)
    found = _fold_duplicate(db, digest, source_ref, approved)
    if found is not None:
        return found, False
    vector = None
    if embedder is not None:
        vectors = embedder.embed([f"{title}. {content}"], query=False)
        vector = vectors[0] if vectors else None
        if vector is not None and kind not in SINGLE_VALUED:
            near = _near_duplicate(db, kind, repository, vector, embedder.model)
            if near is not None:
                _fold(db, near, source_ref, approved)
                return near, False
    try:
        with db.session() as s:
            entry = MemoryEntry(
                kind=kind, repository=repository, title=title, content=content,
                content_hash=digest, key=key, source=source, source_ref=source_ref,
                sources=[source_ref] if source_ref else [], tags=sorted(set(tags))[:20],
                approved=approved, embedding=pack(vector) if vector is not None else None,
                embedding_model=embedder.model if vector is not None and embedder else None)
            s.add(entry)
            s.flush()
            if kind in SINGLE_VALUED and key:
                for old in s.scalars(select(MemoryEntry).where(
                        MemoryEntry.kind == kind, MemoryEntry.key == key,
                        MemoryEntry.repository == repository, MemoryEntry.id != entry.id,
                        MemoryEntry.superseded_by.is_(None))):
                    old.superseded_by = entry.id
            if source.startswith("user"):
                audit.append(s, actor or source, "memory.remembered", repository,
                             {"id": entry.id, "kind": kind, "approved": approved})
            return entry.id, True
    except IntegrityError:  # another process stored the same text meanwhile
        found = _fold_duplicate(db, digest, source_ref, approved)
        if found is None:
            raise
        return found, False


def _fold_duplicate(db: Database, digest: str, source_ref: str | None,
                    approved: bool) -> int | None:
    with db.session() as s:
        entry = s.scalar(select(MemoryEntry).where(MemoryEntry.content_hash == digest))
        if entry is None:
            return None
        _bump(entry, source_ref, approved)
        if entry.superseded_by is not None and entry.kind in SINGLE_VALUED and entry.key:
            # the value went back to an earlier one: that one is current again
            for current in s.scalars(select(MemoryEntry).where(
                    MemoryEntry.kind == entry.kind, MemoryEntry.key == entry.key,
                    MemoryEntry.repository == entry.repository, MemoryEntry.id != entry.id,
                    MemoryEntry.superseded_by.is_(None))):
                current.superseded_by = entry.id
            if entry.correction_reason is None:
                entry.superseded_by = None
        return entry.id


def _fold(db: Database, entry_id: int, source_ref: str | None, approved: bool) -> None:
    with db.session() as s:
        entry = s.get(MemoryEntry, entry_id)
        if entry is not None:
            _bump(entry, source_ref, approved)


def _bump(entry: MemoryEntry, source_ref: str | None, approved: bool) -> None:
    entry.seen_count += 1
    entry.updated_at = _now()
    if source_ref and source_ref not in (entry.sources or []):
        entry.sources = [*(entry.sources or []), source_ref][-20:]
    if approved:
        entry.approved = True


def _near_duplicate(db: Database, kind: str, repository: str | None, vector: list[float],
                    model: str) -> int | None:
    with db.session() as s:
        rows = s.execute(select(MemoryEntry.id, MemoryEntry.embedding).where(
            MemoryEntry.kind == kind, MemoryEntry.repository == repository,
            MemoryEntry.superseded_by.is_(None), MemoryEntry.embedding_model == model)).all()
    best, best_id = 0.0, None
    for entry_id, blob in rows:
        if blob is None:
            continue
        sim = cosine(vector, unpack(blob))
        if sim > best:
            best, best_id = sim, entry_id
    return best_id if best >= NEAR_DUPLICATE else None


# ------------------------------------------------------------------------------ recall
def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def recall(db: Database, query: str, *, repository: str | None = None,
           kinds: Sequence[str] | None = None, limit: int = 8,
           embedder: Embedder | None = None, include_global: bool = True,
           touch: bool = True) -> list[Recalled]:
    """Rank current entries for `query`. With `repository`, only that repository's entries
    (and global ones) are candidates. Each result says why it ranked where it did."""
    stmt = select(MemoryEntry).where(MemoryEntry.superseded_by.is_(None))
    if repository is not None:
        stmt = stmt.where(MemoryEntry.repository == repository
                          if not include_global else
                          (MemoryEntry.repository == repository)
                          | MemoryEntry.repository.is_(None))
    if kinds:
        stmt = stmt.where(MemoryEntry.kind.in_(list(kinds)))
    with db.session() as s:
        rows = list(s.scalars(stmt.order_by(MemoryEntry.updated_at.desc()).limit(5000)))
        for r in rows:
            s.expunge(r)
    query = query.strip()
    qvec = None
    if query and embedder is not None and rows:
        vectors = embedder.embed([query], query=True)
        qvec = vectors[0] if vectors else None
    qtok = _tokens(query)
    now = _now()
    scored: list[Recalled] = []
    for e in rows:
        if not query:
            sim, method = 0.5, "none"
        elif qvec is not None and e.embedding is not None and embedder is not None \
                and e.embedding_model == embedder.model:
            sim, method = max(0.0, cosine(qvec, unpack(e.embedding))), "semantic"
        else:
            sim = len(qtok & _tokens(f"{e.title} {e.content}")) / len(qtok) if qtok else 0.0
            method = "lexical"
        age_days = max(0.0, (now - e.updated_at).total_seconds() / 86400)
        recency = math.pow(0.5, age_days / 90)
        scope = 1.0 if repository is not None and e.repository == repository else 0.5
        weight = min(1.0, KIND_WEIGHT.get(e.kind, 0.5) + (0.1 if e.approved else 0.0))
        score = 0.6 * sim + 0.15 * recency + 0.15 * scope + 0.1 * weight
        scored.append(Recalled(e.id, e.kind, e.repository, e.title, e.content, e.source,
                               e.source_ref, bool(e.approved), e.created_at, e.updated_at,
                               score, {"similarity": round(sim, 4), "method": method,
                                       "recency": round(recency, 3), "scope": scope,
                                       "kind_weight": round(weight, 2)}))
    scored.sort(key=lambda r: (-r.score, -r.id))
    top = scored[:max(1, min(limit, 50))]
    if touch and top:
        with db.session() as s:
            for r in top:
                entry = s.get(MemoryEntry, r.id)
                if entry is not None:
                    entry.use_count += 1
                    entry.last_used_at = now
    return top


def list_entries(db: Database, *, repository: str | None = None, kind: str | None = None,
                 include_superseded: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    stmt = select(MemoryEntry)
    if repository is not None:
        stmt = stmt.where(MemoryEntry.repository == repository)
    if kind is not None:
        stmt = stmt.where(MemoryEntry.kind == kind)
    if not include_superseded:
        stmt = stmt.where(MemoryEntry.superseded_by.is_(None))
    with db.session() as s:
        return [entry_dict(e) for e in s.scalars(
            stmt.order_by(MemoryEntry.updated_at.desc(), MemoryEntry.id.desc())
            .limit(max(1, min(limit, 500))))]


def get_entry(db: Database, entry_id: int) -> dict[str, Any] | None:
    with db.session() as s:
        entry = s.get(MemoryEntry, entry_id)
        return entry_dict(entry) if entry is not None else None


# ------------------------------------------------------------------------------ correct, forget
def _reason(reason: str) -> str:
    reason = _normal(reason)
    if len(reason) < 5:
        raise MemoryError("a reason of at least 5 characters is required")
    if contains_secret(reason):
        raise SecretRefused("the reason contains a credential")
    return reason[:500]


def correct(db: Database, entry_id: int, content: str, *, reason: str, actor: str,
            title: str | None = None, embedder: Embedder | None = None) -> int:
    """Replace an entry's text with a person's correction. → the new entry's id."""
    reason = _reason(reason)
    with db.session() as s:
        old = s.get(MemoryEntry, entry_id)
        if old is None:
            raise KeyError(entry_id)
        if old.superseded_by is not None:
            raise MemoryError(f"memory #{entry_id} was already replaced by #{old.superseded_by}")
        kind, repo, key, tags = old.kind, old.repository, old.key, list(old.tags or [])
        title = title or old.title
    new_id, created = remember(db, kind=kind, title=title, content=content,
                               source="user:correction", source_ref=f"memory:{entry_id}",
                               repository=repo, key=key, tags=tags, approved=True,
                               embedder=embedder, actor=actor)
    if new_id == entry_id:
        raise MemoryError("the correction is identical to the entry")
    with db.session() as s:
        old = s.get(MemoryEntry, entry_id)
        if old is None:  # forgotten meanwhile
            raise KeyError(entry_id)
        old.superseded_by, old.correction_reason = new_id, reason
        audit.append(s, actor, "memory.corrected", repo,
                     {"id": entry_id, "new_id": new_id, "created": created, "reason": reason})
    return new_id


def forget(db: Database, entry_id: int, *, reason: str, actor: str) -> bool:
    """Delete one entry for good."""
    reason = _reason(reason)
    with db.session() as s:
        entry = s.get(MemoryEntry, entry_id)
        if entry is None:
            return False
        details = {"id": entry.id, "kind": entry.kind, "content_hash": entry.content_hash,
                   "reason": reason}
        repo = entry.repository
        s.delete(entry)
        audit.append(s, actor, "memory.forgotten", repo, details)
    return True


def forget_repository(db: Database, repository: str, *, reason: str, actor: str) -> int:
    reason = _reason(reason)
    with db.session() as s:
        ids = list(s.scalars(select(MemoryEntry.id).where(MemoryEntry.repository == repository)))
        if ids:
            s.execute(delete(MemoryEntry).where(MemoryEntry.id.in_(ids)))
        audit.append(s, actor, "memory.forgotten_repository", repository,
                     {"entries": len(ids), "reason": reason})
    return len(ids)


# ------------------------------------------------------------------------------ maintenance
def stats(db: Database) -> dict[str, Any]:
    from sqlalchemy import func

    with db.session() as s:
        active = MemoryEntry.superseded_by.is_(None)
        by_kind = {k: int(c) for k, c in s.execute(
            select(MemoryEntry.kind, func.count()).where(active).group_by(MemoryEntry.kind))}
        repos = [(r, int(c)) for r, c in s.execute(
            select(MemoryEntry.repository, func.count()).where(active)
            .group_by(MemoryEntry.repository).order_by(func.count().desc()).limit(10))]
        total = int(s.scalar(select(func.count()).select_from(MemoryEntry)) or 0)
        current = sum(by_kind.values())
        embedded = int(s.scalar(select(func.count()).where(
            active, MemoryEntry.embedding.is_not(None))) or 0)
        models = sorted({m for m in s.scalars(select(MemoryEntry.embedding_model).distinct())
                         if m})
    return {"total": total, "current": current, "superseded": total - current,
            "by_kind": by_kind, "embedded": embedded, "not_embedded": current - embedded,
            "embedding_models": models,
            "repositories": [{"repository": r, "entries": c} for r, c in repos]}


def reindex(db: Database, embedder: Embedder, *, batch: int = 32) -> int:
    """Embed entries stored without a vector (Ollama was down) or with another model."""
    done = 0
    while True:
        with db.session() as s:
            rows = [(e.id, f"{e.title}. {e.content}") for e in s.scalars(
                select(MemoryEntry).where(
                    (MemoryEntry.embedding.is_(None))
                    | (MemoryEntry.embedding_model != embedder.model))
                .order_by(MemoryEntry.id).limit(batch))]
        if not rows:
            return done
        vectors = embedder.embed([text for _, text in rows], query=False)
        if not vectors:
            return done
        with db.session() as s:
            for (entry_id, _), vector in zip(rows, vectors, strict=True):
                entry = s.get(MemoryEntry, entry_id)
                if entry is not None:
                    entry.embedding, entry.embedding_model = pack(vector), embedder.model
        done += len(rows)


# ------------------------------------------------------------------------------ agent hooks
def recall_for_agents(settings: Settings, db: Database, full_name: str, step: str,
                      query: str | None = None, limit: int = 8) -> list[str]:
    """What the research agent hands to the other agents: the person's instructions for this
    repository first, then the entries most relevant to the work."""
    emb = embedder_for(settings)
    rules = recall(db, "", repository=full_name, kinds=("instruction",), limit=5)
    found = recall(db, query or f"{full_name} {step.replace('_', ' ')}",
                   repository=full_name, limit=limit, embedder=emb)
    seen: set[int] = set()
    out: list[str] = []
    for r in [*rules, *found]:
        if r.id not in seen:
            seen.add(r.id)
            out.append(r.line())
    return out[:limit + 5]


def failed_solutions(db: Database, full_name: str, fingerprint: str,
                     limit: int = 3) -> list[str]:
    """Earlier fixes for this finding that failed, newest first (for the developer)."""
    with db.session() as s:
        return [e.content for e in s.scalars(select(MemoryEntry).where(
            MemoryEntry.kind == "failed_fix", MemoryEntry.repository == full_name,
            MemoryEntry.key == f"finding:{fingerprint}", MemoryEntry.superseded_by.is_(None))
            .order_by(MemoryEntry.updated_at.desc()).limit(limit))]


def remember_goal(settings: Settings, db: Database, goal_id: int, kind: str, target: str,
                  messages: Sequence[Any]) -> int:
    """Record what a finished goal established. → number of new entries."""
    from nexus.agents import messages as m

    emb = embedder_for(settings)
    ref = f"goal:{goal_id}"
    short = target.split("/")[-1]
    created = 0

    def put(**kw: Any) -> None:
        nonlocal created
        try:
            _, new = remember(db, source="agent:documentation", source_ref=ref,
                              repository=target, embedder=emb, **kw)
        except SecretRefused:
            return
        created += int(new)

    started = next((x for x in messages if isinstance(x, m.RepairStarted)), None)
    finding = (started.context.get("finding") or {}) if started else {}
    fingerprint = started.context.get("fingerprint") if started else None
    where = f"{finding.get('path') or '?'}:{finding.get('line') or '?'}"
    label = f"{finding.get('tool', '?')} {finding.get('rule', '?')} at {where}"
    proposals = {(x.attempt): x for x in messages if isinstance(x, m.PatchProposal)}
    verdict = next((x for x in reversed(messages) if isinstance(x, m.ReviewVerdict)), None)
    devops = next((x for x in reversed(messages) if isinstance(x, m.DevOpsReport)), None)

    for x in messages:
        if isinstance(x, m.ArchitectureProfile):
            langs = ", ".join(list(x.languages)[:4]) or "none recognised"
            put(kind="architecture", key="architecture", title=f"Architecture of {short}",
                tags=[*x.frameworks, *x.package_managers],
                content=(f"{x.summary} Languages: {langs}. Frameworks: "
                         f"{', '.join(x.frameworks) or 'none recognised'}. Package managers: "
                         f"{', '.join(x.package_managers) or 'none'}. CI: "
                         f"{', '.join(x.ci) or 'none'}. Projects: {len(x.projects)}."))
        elif isinstance(x, m.ScanReport):
            for f in x.findings:
                if f.status != "open" or f.confidence not in ACTIONABLE:
                    continue  # smells and info are not verified bugs
                put(kind="bug", key=f"bug:{f.tool}:{f.rule}:{f.path}",
                    title=f"{f.rule} in {f.path or 'the repository'}", tags=[f.tool, f.category],
                    content=(f"{f.tool} reported {f.rule} ({f.severity}, {f.confidence} "
                             f"confidence, {f.category}) at {f.path or '?'}:{f.line or '?'}; "
                             f"scan #{x.scan_id}."))
        elif isinstance(x, m.PatchProposal) and not x.applied and fingerprint:
            put(kind="failed_fix", key=f"finding:{fingerprint}", title=f"Failed fix: {label}",
                content=f"Attempt {x.attempt} could not be applied: {x.feedback or 'unknown'}.")
        elif isinstance(x, m.VerificationReport) and fingerprint:
            approach = proposals.get(x.attempt)
            how = approach.explanation if approach and approach.explanation else "no explanation"
            if x.passed:
                put(kind="fix", key=f"finding:{fingerprint}", title=f"Fix: {label}",
                    tags=[str(finding.get("tool", ""))],
                    content=(f"{finding.get('message') or label}. Fixed by: {how} "
                             f"({approach.files if approach else '?'} file(s), "
                             f"{approach.lines if approach else '?'} line(s)); verification "
                             f"passed, target fixed, nothing new introduced."))
            else:
                put(kind="failed_fix", key=f"finding:{fingerprint}",
                    title=f"Failed fix: {label}", tags=[str(finding.get("tool", ""))],
                    content=(f"Attempt {x.attempt} ({how}) failed verification: "
                             f"{x.problems or 'unknown'}."))

    outcome = devops.status if devops and devops.subject == "patch" else None
    parts = [f"{kind.replace('_', ' ')} goal #{goal_id} on {short}"]
    if verdict:
        failed = [c.name for c in verdict.checks if not c.ok]
        parts.append(f"review verdict {verdict.verdict}"
                     + (f" (failed checks: {', '.join(failed)})" if failed else ""))
    if outcome:
        parts.append(f"outcome {outcome}")
    if started:
        parts.append(f"finding {label}")
    put(kind="execution", title=f"Goal #{goal_id}: {kind.replace('_', ' ')} of {short}",
        content="; ".join(parts) + ".")

    policy = _policy_text(settings, db, target)
    if policy:
        put(kind="policy", key="autonomy", title=f"Autonomy policy of {short}", content=policy)
    return created


def _policy_text(settings: Settings, db: Database, full_name: str) -> str | None:
    """The repository's effective autonomy policy, as recorded facts (not used to decide)."""
    try:
        from nexus.core.policy.autonomy import AutonomyPolicy

        eff = AutonomyPolicy(settings, db).effective(full_name)
    except (ValueError, LookupError, OSError) as exc:  # memory must never fail a goal
        log.debug("no policy snapshot for %s: %s", full_name, exc)
        return None
    cats = ", ".join(eff.repair_categories) or "none"
    return (f"mode {eff.mode} ({eff.mode_name}, from {eff.source}); global limit "
            f"{eff.global_mode}; write authorised: {'yes' if eff.write_authorized else 'no'}; "
            f"auto-repair categories: {cats}; max risk {eff.max_risk}; at most "
            f"{eff.max_files} file(s) and {eff.max_lines} line(s) per change, "
            f"{eff.max_prs_per_day} PR(s) a day; rollback {eff.rollback}.")
