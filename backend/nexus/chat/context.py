"""The stored records an answer may use, and whether they may leave this PC.

Every line is tagged private or not where it is read. Anything about a private repository, or a
repository NEXUS does not know, is private; one private line makes the whole request private, and
a private request only ever goes to the local model."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from sqlalchemy import func, select

from nexus.ai.models import Privacy
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy
from nexus.db.models import Approval, CycleRun, Job, RepairJob, Repository, RepositoryScan
from nexus.db.queries import approval_waiting
from nexus.db.session import Database

MAX_REPOSITORIES = 3
MAX_CONTEXT = 6000
_SYSTEM = re.compile(
    r"\b(?:status|approvals?|waiting|pending|attention|jobs?|queue|running|repairs?|cycles?"
    r"|nightly|last night|today|overview|portfolio|repositories|repos|stop(?:ped)?|paused"
    r"|failed|failures?|alerts?|what(?:'s| is) (?:going on|happening|next)|worst|health)\b", re.I)
# Pasted code or a local path has no known origin, so it stays on this PC.
_LOCAL_ONLY = re.compile(r"```|(?:^|[\s\"'(])[a-z]:[\\/]|\\\\\w|^diff --git|^@@ ", re.I | re.M)


@dataclass(frozen=True)
class RepoRef:
    full_name: str
    name: str
    private: bool


@dataclass(frozen=True)
class Source:
    kind: str
    label: str
    href: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "label": self.label, "href": self.href}


@dataclass
class Context:
    lines: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    private: bool = False

    def add(self, line: str, *, private: bool) -> None:
        self.lines.append(" ".join(line.split())[:400])
        self.private = self.private or private

    def text(self) -> str:
        out = "\n".join(self.lines)[:MAX_CONTEXT]
        # the block's own tags cannot be closed or opened by what a repository contains
        return re.sub(r"<(/?)(records|message|web)", r"(\1\2", out, flags=re.I)

    @property
    def privacy(self) -> Privacy:
        return "private" if self.private else "public"


def _ref(repo: Repository) -> RepoRef:
    return RepoRef(repo.full_name, repo.name,
                   bool(repo.is_private) or repo.visibility != "public")


def all_repositories(db: Database) -> list[RepoRef]:
    with db.session() as s:
        return [_ref(r) for r in s.scalars(select(Repository).order_by(Repository.full_name))]


def _name_pattern(name: str) -> re.Pattern[str]:
    """`lumen-ai` is also recognised as "lumen ai", "lumen_ai" and "LumenAI"."""
    parts = [re.escape(p) for p in re.split(r"[-_.\s]+", name) if p]
    return re.compile(r"(?<![A-Za-z0-9])" + r"[-_.\s]*".join(parts) + r"(?![A-Za-z0-9])", re.I)


def named_repositories(repos: Iterable[RepoRef], text: str) -> list[RepoRef]:
    """The inventory repositories the text names, in order; the longest name wins an overlap."""
    found: list[tuple[int, int, RepoRef]] = []
    for repo in repos:
        match = _name_pattern(repo.name).search(text) if repo.name else None
        if match:
            found.append((match.start(), match.end(), repo))
    return [r for a, b, r in sorted(found, key=lambda x: x[0]) if not any(
        c <= a and b <= d and (d - c) > (b - a) for c, d, _ in found)]


def must_stay_local(repos: Iterable[RepoRef], text: str) -> bool:
    """True when the text may not leave this PC: it names a private repository (a false match
    only costs speed; a missed one would leak) or contains pasted code or a local path."""
    return bool(_LOCAL_ONLY.search(text)) or any(
        r.private and r.name and _name_pattern(r.name).search(text) for r in repos)


def sounds_private(repos: Iterable[RepoRef], text: str) -> bool:
    """For dictated text: does it contain something that sounds like a private repository's name?
    Speech recognition splits and misspells names ("store side", "lumen a i"), so compare runs of
    words without spaces. A false match only means a slower, local answer."""
    words = [re.sub(r"\W+", "", w).lower() for w in text.split()]
    words = [w for w in words if w]
    for repo in repos:
        name = re.sub(r"\W+|_", "", repo.name).lower()
        if not repo.private or len(name) < 4:
            continue
        for i in range(len(words)):
            for n in range(1, 6):
                run = "".join(words[i:i + n])
                if len(run) > len(name) + 3:
                    break
                if abs(len(run) - len(name)) <= 3 and SequenceMatcher(
                        None, run, name).ratio() >= 0.8:
                    return True
    return False


def wants_system_state(text: str) -> bool:
    return bool(_SYSTEM.search(text))


def _day(value: object) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if hasattr(value, "strftime") else "never"  # type: ignore[union-attr]


def add_repository(ctx: Context, settings: Settings, db: Database, ref: RepoRef,
                   query: str) -> None:
    """What NEXUS has on record about one repository: inventory, last scan, findings, repairs
    and memory. File contents are never read here."""
    from nexus.intelligence.scan_service import open_findings
    from nexus.memory.embeddings import embedder_for
    from nexus.memory.service import recall

    def add(line: str) -> None:
        ctx.add(line, private=ref.private)

    with db.session() as s:
        repo = s.scalars(select(Repository).where(
            Repository.full_name == ref.full_name)).first()
        if repo is None:
            return
        scan = s.scalars(select(RepositoryScan).where(RepositoryScan.repository_id == repo.id)
                         .order_by(RepositoryScan.id.desc()).limit(1)).first()
        repairs = list(s.scalars(select(RepairJob).where(RepairJob.repository_id == repo.id)
                                 .order_by(RepairJob.id.desc()).limit(3)))
        add(f"Repository {repo.name} ({'private' if ref.private else 'public'}): "
            f"{repo.description or 'no description'}; main language "
            f"{repo.primary_language or 'unknown'}; category {repo.category}; health score "
            f"{repo.health_score if repo.health_score is not None else 'not scanned yet'}; "
            f"open pull requests {repo.open_pr_count if repo.open_pr_count is not None else '?'}.")
        ctx.sources.append(Source("repository", repo.name, "/repositories"))
        if scan is not None:
            add(f"Latest scan of {repo.name}: {scan.status}, "
                f"{_day(scan.finished_at or scan.started_at)}.")
        for r in repairs:
            add(f"Repair #{r.id} in {repo.name}: {r.status}, risk {r.risk_tier or 'unknown'}. "
                f"{(r.explanation or '')[:200]}")
            ctx.sources.append(Source("repair", f"Repair #{r.id}", "/tasks"))
    findings = open_findings(db, ref.full_name)
    add(f"Open findings in {ref.name}: {len(findings)}.")
    for f in findings[:8]:
        add(f"Finding #{f.id} in {ref.name}: {f.severity} {f.category}, {f.tool} {f.rule} at "
            f"{f.path or '?'}:{f.line or '?'}: {f.message[:200]}")
    if findings:
        ctx.sources.append(Source(
            "findings", f"{len(findings)} open finding{'' if len(findings) == 1 else 's'}",
            "/repositories"))
    # only this repository's own memory: a global note may mention another, private one
    for m in recall(db, query, repository=ref.full_name, limit=4, include_global=False,
                    embedder=embedder_for(settings), touch=False):
        add(f"Memory #{m.id} about {ref.name}: {m.title}. {m.content[:250]}")
        ctx.sources.append(Source("memory", f"Memory #{m.id}", "/memory"))


def add_system_state(ctx: Context, settings: Settings, db: Database,
                     allowed: Callable[[str], bool]) -> None:
    """Counts, waiting approvals, recent jobs, the latest nightly cycle. Items about a repository
    whose policy forbids AI analysis are counted, not described."""
    policy = AutonomyPolicy(settings, db).global_settings()
    repos = {r.full_name.lower(): r for r in all_repositories(db)}

    def item(target: str | None, line: str) -> bool:
        if target is None:
            ctx.add(line, private=False)
            return True
        ref = repos.get(target.lower())
        if not allowed(target):
            return False
        ctx.add(line, private=ref is None or ref.private)
        return True

    hidden = 0
    ctx.add("Emergency STOP is " + ("ON: no scan, repair or other action can run."
                                    if policy["stop"] else "off."), private=False)
    ctx.add(f"Global autonomy mode {policy['mode']} ({policy['mode_name']}).", private=False)
    ctx.add(f"Repositories in the inventory: {len(repos)}.", private=False)
    with db.session() as s:
        approvals = list(s.scalars(select(Approval).where(*approval_waiting())
                                   .order_by(Approval.id)))
        ctx.add(f"Approvals waiting for the owner: {len(approvals)}.", private=False)
        for a in approvals[:5]:
            hidden += not item(a.repository, f"Approval #{a.id}: {a.kind} for "
                               f"{a.repository.split('/')[-1]}, risk {a.risk_tier or 'unknown'}: "
                               f"{a.title}")
        counts = {str(k): int(n) for k, n in s.execute(
            select(Job.status, func.count(Job.id)).group_by(Job.status)).all()}
        ctx.add("Jobs by status: " + (", ".join(f"{k} {n}" for k, n in sorted(counts.items()))
                                      or "none") + ".", private=False)
        for j in s.scalars(select(Job).where(Job.status.in_(("running", "queued", "failed")))
                           .order_by(Job.id.desc()).limit(6)):
            hidden += not item(j.target, f"Job #{j.id}: {j.kind} "
                               f"{(j.target or 'all repositories').split('/')[-1]}, {j.status}.")
        lowest = [r for r in s.scalars(select(Repository).where(
            Repository.health_score.is_not(None)).order_by(Repository.health_score).limit(3))]
        for r in lowest:
            hidden += not item(r.full_name, f"Low health: {r.name}, score {r.health_score}.")
        cycle = s.scalars(select(CycleRun).order_by(CycleRun.id.desc()).limit(1)).first()
        if cycle is not None:
            ctx.add(f"Latest nightly cycle: {cycle.status}, started {_day(cycle.started_at)}.",
                    private=False)
    if hidden:
        ctx.add(f"{hidden} item(s) not described: the autonomy policy forbids AI analysis there.",
                private=False)
    ctx.sources.append(Source("system", "Live system status", "/"))
