"""The agents. Each owns one role, reads typed messages and does real work through the existing
NEXUS services: the scanner, the sandbox, the local AI router, the read-only GitHub client and
the repair steps. None of them writes to a repository except DevOps, and only through the
autonomy policy and the policy-checked GitHub writer.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from nexus.agents.messages import (
    AnyMessage,
    ArchitectureProfile,
    DevOpsReport,
    DocReport,
    FindingRef,
    PastRepair,
    PatchProposal,
    RepairStarted,
    ResearchBrief,
    ReviewCheck,
    ReviewVerdict,
    ScanReport,
    SecurityReport,
    VerificationReport,
)
from nexus.agents.runtime import AgentContext, PermanentError, TaskCancelled
from nexus.agents.store import TaskSpec
from nexus.ai.models import AIRequest, ProviderError, RoutingFailure
from nexus.ai.structured import StructuredOutputError, generate_json
from nexus.core.policy import WritePolicy
from nexus.core.policy.autonomy import HARD_MAX_FILES, HARD_MAX_LINES
from nexus.db.models import AgentMessage, RepairJob, Repository, RepositoryScan, ScanFinding
from nexus.redaction import redact

if TYPE_CHECKING:
    from nexus.repair.improvements import ImprovementCandidate

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
REPAIR_FOLLOW_UP = ("security", "reviewer", "devops")


def _repo(ctx: AgentContext) -> Repository:
    with ctx.db.session() as s:
        repo = s.scalars(select(Repository).where(Repository.full_name == ctx.target)).first()
        if repo is None:
            raise PermanentError(f"{ctx.target} is not in the inventory")
        s.expunge(repo)
        return repo


def _latest_scan(ctx: AgentContext, repo_id: int) -> RepositoryScan | None:
    with ctx.db.session() as s:
        scan = s.scalars(select(RepositoryScan).where(
            RepositoryScan.repository_id == repo_id,
            RepositoryScan.status.in_(("succeeded", "partial"))).order_by(
            RepositoryScan.id.desc()).limit(1)).first()
        if scan is not None:
            s.expunge(scan)
        return scan


def _finding_refs(ctx: AgentContext, scan_id: int, limit: int = 25,
                  open_only: bool = True) -> list[FindingRef]:
    with ctx.db.session() as s:
        q = select(ScanFinding).where(ScanFinding.scan_id == scan_id)
        if open_only:
            q = q.where(ScanFinding.status.in_(("open", "fixing")))
        rows = list(s.scalars(q))
    rows.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.id))
    return [FindingRef(id=f.id, tool=f.tool, rule=f.rule, severity=f.severity,
                       confidence=f.confidence, category=f.category, path=f.path, line=f.line,
                       status=f.status) for f in rows[:limit]]


def _ai_allowed(ctx: AgentContext) -> bool:
    policy = WritePolicy(ctx.settings, ctx.db).autonomy
    return policy.effective(ctx.target).permission("ai_analysis") == "allow"


def _repair(ctx: AgentContext) -> tuple[RepairStarted, Any]:
    from nexus.repair.service import context_from_dict

    started = ctx.require(RepairStarted)
    return started, context_from_dict(started.context)


def _job(ctx: AgentContext, job_id: int) -> RepairJob:
    with ctx.db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None:
            raise PermanentError(f"repair job {job_id} does not exist")
        s.expunge(job)
        return job


def _job_dir(ctx: AgentContext, job_id: int, tag: str) -> Path:
    return ctx.settings.workspace_dir / "jobs" / f"job-{job_id}-{tag}-t{ctx.task.id}"


async def _cleanup(path: Path) -> None:
    if path.exists():
        await asyncio.to_thread(shutil.rmtree, path, True)


# ====================================================================== manager
class Manager:
    role = "manager"
    description = ("Plans each goal into tasks for the other agents, owns replanning (another "
                   "patch attempt when verification fails) and closes the goal.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        kind = ctx.task.goal_kind
        if kind == "repo_review":
            return self._plan_review(ctx)
        if kind == "repair":
            return await self._plan_repair(ctx)
        raise PermanentError(f"no plan for goal kind {kind!r}")

    def _plan_review(self, ctx: AgentContext) -> dict[str, Any]:
        if ctx.task.checkpoint.get("planned"):
            return {"status": "planned", "tasks": ctx.task.checkpoint["planned"]}
        _repo(ctx)  # must exist
        res = (f"clone:{ctx.target.lower()}",)
        rescan = bool(ctx.task.goal_params.get("rescan"))
        [research] = ctx.add_tasks([TaskSpec("research", "collect", (ctx.task.id,))])
        [scan] = ctx.add_tasks([TaskSpec("analyst", "scan", (research,), {"rescan": rescan},
                                         resources=res, timeout_s=3600, priority=50)])
        [ci] = ctx.add_tasks([TaskSpec("devops", "inspect_ci", (research,))])
        [arch] = ctx.add_tasks([TaskSpec("architect", "profile", (scan,), resources=res,
                                         timeout_s=900)])
        [sec] = ctx.add_tasks([TaskSpec("security", "assess", (scan,))])
        [rev] = ctx.add_tasks([TaskSpec("reviewer", "review_repository", (arch, sec, ci))])
        [doc] = ctx.add_tasks([TaskSpec("documentation", "report", (rev,), run_when="always")])
        planned = [research, scan, ci, arch, sec, rev, doc]
        ctx.checkpoint(planned=planned)
        return {"status": "planned", "tasks": planned}

    async def _plan_repair(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.repair.fixture import next_fixable
        from nexus.repair.service import (
            RepairError,
            context_to_dict,
            start_improvement_job,
            start_repair,
        )

        if ctx.task.checkpoint.get("planned"):
            return {"status": "planned", "tasks": ctx.task.checkpoint["planned"]}
        WritePolicy(ctx.settings, ctx.db).check_operation("propose_patch", ctx.target)
        job_id = ctx.task.checkpoint.get("repair_job_id")
        problem = ctx.task.goal_params.get("self_problem")
        if job_id is None:
            finding = None if problem is not None else (
                ctx.task.goal_params.get("finding_id") or next_fixable(ctx.db, ctx.target))
            if finding is not None:
                self._release_orphans(ctx, int(finding))
                try:
                    repair_ctx, job_id = start_repair(ctx.db, int(finding))
                except RepairError as exc:
                    raise PermanentError(str(exc)) from exc
                ctx.checkpoint(
                    repair_job_id=job_id,
                    finding_id=int(finding),
                    context=context_to_dict(repair_ctx),
                )
            else:
                self._release_improvement_orphans(ctx)
                def known_crash(root: Path) -> ImprovementCandidate:
                    from nexus.maintenance.service import MaintenanceError, candidate_for

                    try:
                        return candidate_for(ctx.db, int(problem or 0), root)
                    except MaintenanceError as exc:
                        raise PermanentError(str(exc)) from exc

                imp_ctx, job_id, decline = await start_improvement_job(
                    ctx.settings, ctx.db, ctx.target, router=ctx.router(),
                    choose=known_crash if problem is not None else None,
                )
                if imp_ctx is None or job_id is None:
                    return {
                        "status": "no_worthwhile_improvement",
                        "reason": decline or "no worthwhile improvement identified",
                    }
                ctx.checkpoint(
                    repair_job_id=job_id,
                    finding_id=None,
                    context=context_to_dict(imp_ctx),
                )
        raw_fid = ctx.task.checkpoint.get("finding_id")
        ctx.send(RepairStarted(
            repair_job_id=int(job_id),
            finding_id=int(raw_fid) if raw_fid is not None else None,
            context=ctx.task.checkpoint["context"],
        ))
        res = (f"clone:{ctx.target.lower()}",)
        ids = ctx.add_tasks([
            TaskSpec("research", "repair_brief", (ctx.task.id,)),
            TaskSpec("developer", "patch", (-1,), {"attempt": 1}, resources=res,
                     timeout_s=900),
            TaskSpec("tester", "verify", (-1,), {"attempt": 1}, resources=res, timeout_s=3600),
            TaskSpec("security", "check_patch", (-1,), {"attempt": 1}),
            TaskSpec("reviewer", "review_patch", (-1,), {"attempt": 1}),
            TaskSpec("devops", "route", (-1,), max_attempts=1),
            TaskSpec("documentation", "record", (-1,), run_when="always"),
        ])
        ctx.checkpoint(planned=ids)
        return {"status": "planned", "repair_job_id": job_id, "tasks": ids}

    @staticmethod
    def _release_improvement_orphans(ctx: AgentContext) -> None:
        """Release crashed `generating` (attempts == 0) improvement jobs left by a planner."""
        from nexus.repair.improvements import release_stale_improvement_orphans

        with ctx.db.session() as s:
            repo_id = s.scalars(
                select(Repository.id).where(Repository.full_name == ctx.target)
            ).first()
        if repo_id is not None:
            release_stale_improvement_orphans(
                ctx.db,
                repo_id,
                ctx.target,
                stale_minutes=0,
                exclude_goal_id=ctx.task.goal_id,
            )

    @staticmethod
    def _release_orphans(ctx: AgentContext, finding_id: int) -> None:
        """A planner that crashed between starting a repair and saving its checkpoint leaves a
        never-attempted job and a finding marked `fixing`: release both before starting."""
        with ctx.db.session() as s:
            finding = s.get(ScanFinding, finding_id)
            if finding is None or finding.status != "fixing":
                return
            orphans = list(s.scalars(select(RepairJob).where(
                RepairJob.finding_id == finding_id, RepairJob.status == "generating",
                RepairJob.attempts == 0)))
            for job in orphans:
                job.status, job.error = "failed", "abandoned by an interrupted planner"
            if orphans:
                finding.status = "open"


# ====================================================================== research
class Research:
    role = "research"
    description = ("Collects what is already known: inventory facts, open findings, earlier "
                   "repair attempts and their outcomes, and relevant long-term memory.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        return await asyncio.to_thread(self._collect, ctx)

    def _collect(self, ctx: AgentContext) -> dict[str, Any]:
        repo = _repo(ctx)
        scan = _latest_scan(ctx, repo.id)
        facts: dict[str, Any] = {
            "visibility": repo.visibility, "language": repo.primary_language,
            "category": repo.category, "default_branch": repo.default_branch,
            "archived": repo.is_archived, "size_kb": repo.size_kb,
            "health": repo.health_score, "open_prs": repo.open_pr_count,
            "workflows": repo.workflow_count,
            "last_scanned": repo.last_scanned_at.isoformat() if repo.last_scanned_at else None,
            "last_commit": repo.last_commit_at.isoformat() if repo.last_commit_at else None}
        findings = _finding_refs(ctx, scan.id) if scan else []
        fingerprint: str | None = None
        imp_mode = False
        topic = " ".join(f"{f.rule} {f.path or ''}" for f in findings[:8])
        if ctx.task.step == "repair_brief":
            _, rctx = _repair(ctx)
            fingerprint = rctx.fingerprint
            imp_mode = rctx.job_kind == "improvement"
            topic = f"{rctx.finding.tool} {rctx.finding.rule} {rctx.finding.message}"
        with ctx.db.session() as s:
            q = select(RepairJob, ScanFinding).outerjoin(
                ScanFinding, ScanFinding.id == RepairJob.finding_id).where(
                RepairJob.repository_id == repo.id)
            if fingerprint:
                if imp_mode:
                    q = q.where(RepairJob.subject_key == fingerprint)
                else:
                    q = q.where(ScanFinding.fingerprint == fingerprint)
            rows = s.execute(q.order_by(RepairJob.id.desc()).limit(10)).all()
            history = [PastRepair(job_id=j.id, status=j.status, rule=f.rule if f else None,
                                  error=redact(j.error or "")[:200] or None) for j, f in rows]
        notes = []
        if scan is None:
            notes.append("no completed scan yet")
        failed = [h for h in history if h.status in ("failed", "rolled_back", "blocked")]
        if fingerprint and failed:
            notes.append(f"{len(failed)} earlier attempt(s) at this finding did not succeed; "
                         "the last error: " + (failed[0].error or "unknown"))
        memory = self._memory(ctx, repo.full_name, topic)
        ctx.send(ResearchBrief(repository=repo.full_name, facts=facts, open_findings=findings,
                               history=history, memory=memory, notes=notes))
        return {"findings": len(findings), "history": len(history), "memory": len(memory)}

    @staticmethod
    def _memory(ctx: AgentContext, full_name: str, topic: str) -> list[str]:
        from nexus.memory.service import recall_for_agents

        return recall_for_agents(ctx.settings, ctx.db, full_name, ctx.task.step,
                                 query=f"{ctx.task.step.replace('_', ' ')} {topic}".strip())


# ====================================================================== repository analyst
class Analyst:
    role = "analyst"
    description = ("Repository analyst: runs (or reuses a fresh) sandboxed scan and reports "
                   "result, coverage, confidence and the findings.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.intelligence.scan_service import scan_repository

        repo = _repo(ctx)
        scan = _latest_scan(ctx, repo.id)
        max_age = timedelta(hours=float(ctx.task.input.get("max_age_h", 24)))
        fresh = bool(ctx.task.input.get("rescan")) or scan is None or (
            scan.finished_at is None or datetime.now(UTC) - scan.finished_at > max_age)
        if fresh and ctx.task.checkpoint.get("scan_id"):
            fresh = False  # crash after the scan finished: reuse it instead of scanning again
        if fresh:
            report = await asyncio.to_thread(
                scan_repository, ctx.settings, ctx.db, repo.full_name,
                cancel_event=ctx.thread_cancel,
                should_cancel=lambda: ctx.cancelled() or ctx.settings.stop_file.exists(),
            )
            if report.status == "cancelled":
                raise TaskCancelled("scan cancelled")
            ctx.checkpoint(scan_id=report.scan_id)
            msg = ScanReport(repository=repo.full_name, scan_id=report.scan_id, fresh=True,
                             status=report.status, result=report.result,
                             health=report.health_score, coverage=report.coverage,
                             confidence=report.confidence, head_sha=report.head_sha,
                             counts=dict(report.counts),
                             findings=_finding_refs(ctx, report.scan_id))
        else:
            if scan is None:
                raise PermanentError("no scan to reuse")
            summary = scan.summary or {}
            msg = ScanReport(repository=repo.full_name, scan_id=scan.id, fresh=False,
                             status=scan.status, result=summary.get("result"),
                             health=scan.health_score, coverage=summary.get("coverage"),
                             confidence=summary.get("confidence"), head_sha=scan.head_sha,
                             counts={k: int(v) for k, v in (summary.get("counts") or {}).items()},
                             findings=_finding_refs(ctx, scan.id))
        ctx.send(msg)
        return {"scan_id": msg.scan_id, "fresh": msg.fresh, "result": msg.result}


# ====================================================================== architect
_FRAMEWORKS = {"next": "Next.js", "react": "React", "vue": "Vue", "svelte": "Svelte",
               "@angular/core": "Angular", "express": "Express", "fastify": "Fastify",
               "@nestjs/core": "NestJS", "three": "Three.js", "@react-three/fiber": "R3F",
               "prisma": "Prisma", "@prisma/client": "Prisma", "vite": "Vite",
               "tailwindcss": "Tailwind CSS", "electron": "Electron", "hono": "Hono",
               "drizzle-orm": "Drizzle", "@supabase/supabase-js": "Supabase"}
_PY_FRAMEWORKS = {"fastapi": "FastAPI", "django": "Django", "flask": "Flask",
                  "sqlalchemy": "SQLAlchemy", "pydantic": "Pydantic", "torch": "PyTorch",
                  "langchain": "LangChain", "streamlit": "Streamlit", "pytest": "pytest"}


class Architect:
    role = "architect"
    description = ("Builds the repository's architecture profile from its tree: languages, "
                   "frameworks, package managers, projects, CI and layout (no code executed).")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.workspace.clones import ensure_clone

        repo = _repo(ctx)
        if not repo.default_branch:
            raise PermanentError("repository is empty (no default branch)")
        clone = await asyncio.to_thread(ensure_clone, ctx.settings.workspace_dir,
                                        repo.full_name, repo.default_branch, repo.size_kb,
                                        ctx.settings.max_repo_size_mb,
                                        auth_mode=ctx.settings.github_auth_mode)
        ctx.check_cancelled()
        profile = await asyncio.to_thread(self.describe, clone.path)
        summary, model = self._summary(profile), None
        if _ai_allowed(ctx) and ctx.task.input.get("ai_summary", True):
            summary, model = await self._ai_summary(ctx, repo, profile, summary)
        msg = ArchitectureProfile(repository=repo.full_name, head_sha=clone.head_sha,
                                  summary=summary, summary_model=model, **profile)
        ctx.send(msg)
        return {"frameworks": msg.frameworks, "projects": len(msg.projects)}

    @staticmethod
    def describe(root: Path) -> dict[str, Any]:
        from nexus.intelligence.profile import build_profile

        prof = build_profile(root)
        frameworks: set[str] = set()
        managers: set[str] = set()
        projects: list[dict[str, Any]] = []
        for node in prof.node:
            managers.add(node.package_manager)
            try:
                pkg = json.loads((root / node.path / "package.json").read_text(
                    encoding="utf-8", errors="ignore"))
            except (OSError, ValueError):
                pkg = {}
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            frameworks.update(name for dep, name in _FRAMEWORKS.items() if dep in deps)
            projects.append({"path": node.path or ".", "kind": "node",
                             "manager": node.package_manager, "typescript": node.has_typescript,
                             "tests": node.test_runner, "lint": node.has_eslint,
                             "scripts": sorted(node.scripts)[:12]})
        for py in prof.python:
            managers.add(py.manager)
            text = ""
            for name in [*py.requirement_files, "pyproject.toml"]:
                try:
                    text += (root / py.path / name).read_text(encoding="utf-8",
                                                              errors="ignore").lower()
                except OSError:
                    continue
            frameworks.update(n for dep, n in _PY_FRAMEWORKS.items()
                              if re.search(rf"(^|[\s\"'\[,]){re.escape(dep)}\b", text))
            projects.append({"path": py.path or ".", "kind": "python", "manager": py.manager,
                             "tests": "pytest" if py.has_tests else None})
        workflows = root / ".github" / "workflows"
        ci = sorted(p.name for p in workflows.glob("*.y*ml")) if workflows.is_dir() else []
        layout = sorted(p.name + ("/" if p.is_dir() else "") for p in root.iterdir()
                        if not p.name.startswith(".git") and p.name != ".nexus")[:20]
        return {"languages": dict(sorted(prof.languages.items(), key=lambda kv: -kv[1])[:8]),
                "frameworks": sorted(frameworks), "package_managers": sorted(managers),
                "projects": projects[:20], "ci": ci, "containers": prof.dockerfile,
                "layout": layout}

    @staticmethod
    def _summary(p: dict[str, Any]) -> str:
        langs = ", ".join(list(p["languages"])[:3]) or "no recognised source files"
        fw = ", ".join(p["frameworks"]) or "no recognised frameworks"
        return (f"{len(p['projects'])} project(s) in {langs}; frameworks: {fw}; "
                f"package managers: {', '.join(p['package_managers']) or 'none'}; "
                f"CI workflows: {len(p['ci'])}; container: {'yes' if p['containers'] else 'no'}.")

    @staticmethod
    async def _ai_summary(ctx: AgentContext, repo: Repository, profile: dict[str, Any],
                          fallback: str) -> tuple[str, str | None]:
        # facts as plain lines: given JSON, the small local model echoes it back instead of
        # summarising (observed with qwen3:4b on the fixture)
        prompt = ("Facts about a code repository:\n" + facts_text(repo.name, profile)[:6000]
                  + "\n\nWrite a summary of its architecture for an engineer in at most three "
                  "sentences, using only these facts. Answer as a JSON object with exactly one "
                  'key, "summary", whose value is the summary text.')
        request = AIRequest("architecture_summary", prompt, complexity="low",
                            privacy="private" if repo.is_private else "public",
                            max_output_tokens=400, temperature=0.1, timeout_s=180)
        try:
            data, response = await generate_json(ctx.router(), request, ("summary",),
                                                 repo=repo.full_name)
        except (RoutingFailure, ProviderError, StructuredOutputError) as exc:
            return fallback + f" (AI summary unavailable: {exc.__class__.__name__})", None
        return clean_summary(str(data.get("summary") or ""), fallback), response.model


_REASONING = re.compile(r"^(we are|we need|we have|let me|let's|okay|ok,|first,|the task|"
                        r"i need|i will|i'll|alright|so,|hmm)", re.I)


def facts_text(name: str, p: dict[str, Any]) -> str:
    """The architecture profile as plain bullet lines, for the model's prompt."""
    projects = "; ".join(f"{x['path']} ({x['kind']}, {x['manager']}, tests: "
                         f"{x.get('tests') or 'none'})" for x in p["projects"])
    return "\n".join([
        f"- Repository: {name}",
        "- Languages (files): " + (", ".join(f"{k} ({v})" for k, v in p["languages"].items())
                                   or "none recognised"),
        "- Frameworks: " + (", ".join(p["frameworks"]) or "none recognised"),
        "- Package managers: " + (", ".join(p["package_managers"]) or "none"),
        "- Projects: " + (projects or "none"),
        "- CI workflows: " + (", ".join(p["ci"]) or "none"),
        "- Container: " + ("Dockerfile" if p["containers"] else "none"),
        "- Top-level entries: " + (", ".join(p["layout"]) or "none")])


def clean_summary(text: str, fallback: str) -> str:
    """At most three sentences of the model's summary, or the factual fallback when the reply
    is empty, too long, or reads like the model's reasoning rather than a summary."""
    text = " ".join(re.sub(r"<think>.*?</think>", "", text, flags=re.S).split())
    text = " ".join(re.split(r"(?<=[.!?])\s+", text)[:3])
    if not text or len(text) > 900 or _REASONING.match(text):
        return fallback
    return redact(text)


# ====================================================================== security
_SUPPRESS = re.compile(r"#\s*noqa|#\s*type:\s*ignore|eslint-disable|@ts-ignore|@ts-nocheck|"
                       r"@ts-expect-error|#\s*nosec|#\s*pragma:\s*no cover|pylint:\s*disable")


class Security:
    role = "security"
    description = ("Assesses security findings of a repository, and checks every verified "
                   "patch for secrets, newly introduced problems and sensitive paths.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        if ctx.task.step == "assess":
            return await asyncio.to_thread(self._assess, ctx)
        return await asyncio.to_thread(self._check_patch, ctx)

    def _assess(self, ctx: AgentContext) -> dict[str, Any]:
        scan = ctx.require(ScanReport)
        if scan.scan_id is None:
            raise PermanentError("scan report has no scan")
        refs = _finding_refs(ctx, scan.scan_id, limit=500)
        real = [f for f in refs if f.confidence in ("confirmed", "probable")]
        critical = sum(1 for f in real if f.severity == "critical")
        high = sum(1 for f in real if f.severity == "high")
        secrets = sum(1 for f in real if f.category == "secret")
        verdict = "fail" if critical else "attention" if high or secrets else "pass"
        issues = [f"{f.severity}: {f.tool} {f.rule} {f.path or '-'}:{f.line or '-'} "
                  f"({f.confidence})" for f in real if f.severity in ("critical", "high")
                  or f.category in ("secret", "security")][:15]
        if scan.coverage is not None and scan.coverage < 1:
            issues.append(f"scan coverage {scan.coverage:.0%}: some checks did not run")
        ctx.send(SecurityReport(repository=scan.repository, subject="repository",
                                verdict=verdict, critical=critical, high=high, secrets=secrets,
                                issues=issues))
        return {"verdict": verdict, "critical": critical, "high": high}

    def _check_patch(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.intelligence.secrets_scan import RULES, _is_placeholder

        started, rctx = _repair(ctx)
        verification = ctx.require(VerificationReport)
        job = _job(ctx, started.repair_job_id)
        issues: list[str] = []
        if not verification.passed:
            issues.append("the patch did not pass verification")
        if verification.diff_hash != job.diff_hash:
            issues.append("the stored patch changed after it was verified")
        secrets = 0
        for line in _added_lines(job.diff or ""):
            for rule, pattern, _sev in RULES:
                match = pattern.search(line)
                if match and not _is_placeholder(rule, match.group(0)):
                    secrets += 1
                    issues.append(f"the patch adds a possible {rule} (value not shown)")
        if verification.introduced:
            issues.append(f"{len(verification.introduced)} new finding(s) after the patch")
        high = 1 if job.risk_tier == "high" else 0
        if job.risk_tier in ("high", "critical"):
            issues.append(f"risk tier {job.risk_tier}: " + "; ".join(job.risk_reasons or [])[:200])
        verdict = "fail" if (secrets or verification.introduced or not verification.passed
                             or verification.diff_hash != job.diff_hash
                             or job.risk_tier == "critical") else \
            "attention" if high else "pass"
        attempt = int(ctx.task.input.get("attempt", 1))
        ctx.send(SecurityReport(repository=rctx.full_name, subject="patch", verdict=verdict,
                                high=high, secrets=secrets, issues=issues,
                                repair_job_id=job.id, diff_hash=job.diff_hash),
                 key=f"a{attempt}")
        return {"verdict": verdict, "issues": len(issues)}


def _added_lines(diff: str) -> list[str]:
    return [line[1:] for line in diff.splitlines()
            if line.startswith("+") and not line.startswith("+++")]


def _removed_lines(diff: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    current = ""
    for line in diff.splitlines():
        if line.startswith("--- a/"):
            current = line[6:]
        elif line.startswith("-") and not line.startswith("---"):
            out.append((current, line[1:]))
    return out


# ====================================================================== developer
def _with_memory(ctx: AgentContext, rctx: Any, feedback: str | None) -> str | None:
    """Add earlier failed fixes for this finding (long-term memory) to the developer's brief."""
    from nexus.memory.service import failed_solutions

    earlier = failed_solutions(ctx.db, rctx.full_name, rctx.fingerprint)
    if not earlier:
        return feedback
    note = ("Earlier fixes for this finding that failed (do not repeat them):\n- "
            + "\n- ".join(earlier))
    return f"{feedback}\n\n{note}" if feedback else note


class Developer:
    role = "developer"
    description = ("Writes the patch: asks the local model for minimal edits to fix one "
                   "finding and applies them to a fresh copy of the repository.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.repair.edits import EditError
        from nexus.repair.service import (
            RepairError,
            RepairOutcome,
            block_critical,
            checked_clone,
            develop_improvement_patch,
            develop_patch,
        )

        started, rctx = _repair(ctx)
        attempt = int(ctx.task.input.get("attempt", 1))
        job = _job(ctx, started.repair_job_id)
        done = ctx.task.checkpoint.get("diff_hash")
        if done and job.diff_hash == done:  # finished before a crash: do not ask the model again
            msg = PatchProposal(repair_job_id=job.id, attempt=attempt, applied=True,
                                diff_hash=done, files=int((job.change_stats or {}).get("files", 0)),
                                lines=int((job.change_stats or {}).get("lines", 0)),
                                risk_tier=job.risk_tier, explanation=job.explanation or "",
                                model=job.model)
            ctx.send(msg, key=f"a{attempt}")
            return {"applied": True, "resumed": True}
        job_dir = _job_dir(ctx, job.id, f"dev{attempt}")
        try:
            clone = await checked_clone(ctx.settings, rctx)
            ctx.check_cancelled()
            try:
                dev_fn = (
                    develop_improvement_patch
                    if rctx.job_kind == "improvement"
                    else develop_patch
                )
                patch, proposal = await dev_fn(
                    ctx.settings, ctx.db, rctx, job.id, router=ctx.router(), clone_path=clone,
                    job_dir=job_dir, attempt=attempt,
                    feedback=_with_memory(ctx, rctx, ctx.task.input.get("feedback")))
            except EditError as exc:
                ctx.send(PatchProposal(repair_job_id=job.id, attempt=attempt, applied=False,
                                       feedback=f"the edits could not be applied: {exc}"),
                         key=f"a{attempt}")
                return {"applied": False}
            outcome = RepairOutcome(job.id, "failed")
            blocked = block_critical(ctx.db, started.finding_id, job.id, patch, proposal,
                                     outcome)
            ctx.checkpoint(diff_hash=patch.diff_hash)
            stats = job_stats(patch)
            ctx.send(PatchProposal(repair_job_id=job.id, attempt=attempt, applied=True,
                                   diff_hash=patch.diff_hash, files=stats[0], lines=stats[1],
                                   risk_tier=outcome.risk_tier if blocked else
                                   _job(ctx, job.id).risk_tier, blocked=blocked,
                                   explanation=proposal.explanation, model=proposal.model,
                                   feedback="; ".join(outcome.reasons) if blocked else None),
                     key=f"a{attempt}")
            return {"applied": True, "blocked": blocked, "model": proposal.model}
        except RepairError as exc:
            raise PermanentError(str(exc)) from exc
        except StructuredOutputError as exc:
            raise RuntimeError(f"model output unusable: {exc}") from exc
        finally:
            await _cleanup(job_dir)


def job_stats(patch: Any) -> tuple[int, int]:
    return len(patch.changes), sum(c.added + c.removed for c in patch.changes)


# ====================================================================== tester
class Tester:
    role = "tester"
    description = ("Verifies a patch: rebuilds the patched tree from the stored, pinned "
                   "contents and rescans it in the network-isolated sandbox.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.repair.service import (
            RepairError,
            _update,
            checked_clone,
            materialize,
            verify_patch,
        )

        started, rctx = _repair(ctx)
        attempt = int(ctx.task.input.get("attempt", 1))
        proposal = next((p for p in reversed(ctx.inbox(PatchProposal))
                         if p.attempt == attempt), None)
        if proposal is None:
            raise PermanentError(f"no patch proposal for attempt {attempt}")
        if not proposal.applied or proposal.blocked:
            msg = VerificationReport(repair_job_id=started.repair_job_id, attempt=attempt,
                                     passed=False, diff_hash=proposal.diff_hash,
                                     problems=proposal.feedback or "no applicable patch")
            ctx.send(msg, key=f"a{attempt}")
            return {"passed": False, "ran": False}
        job_dir = _job_dir(ctx, started.repair_job_id, f"test{attempt}")
        try:
            clone = await checked_clone(ctx.settings, rctx)
            digest = await materialize(started.repair_job_id, ctx.db, clone, job_dir)
            evidence: dict[str, Any]
            if digest != proposal.diff_hash:
                passed, evidence, problems = False, {"passed": False}, (
                    "the stored patch is not the one the developer proposed")
            else:
                ctx.check_cancelled()
                job = _job(ctx, started.repair_job_id)
                passed, evidence, problems = await asyncio.to_thread(
                    verify_patch, ctx.settings, rctx, job_dir, None,
                    diff_hash=digest,
                    changed_paths=sorted(job.patch or {}),
                    baseline_root=clone,
                    cancel_event=ctx.thread_cancel,
                    should_cancel=lambda: ctx.cancelled() or ctx.settings.stop_file.exists(),
                )
            _update(ctx.db, started.repair_job_id, verification=evidence)
            ctx.send(VerificationReport(
                repair_job_id=started.repair_job_id, attempt=attempt, passed=passed,
                diff_hash=digest, target_fixed=bool(evidence.get("target_fixed")),
                introduced=[str(x) for x in evidence.get("introduced") or []],
                coverage=evidence.get("coverage"),
                baseline_coverage=evidence.get("baseline_coverage"), problems=problems),
                key=f"a{attempt}")
            return {"passed": passed, "ran": True, "problems": problems[:300]}
        except RepairError as exc:
            raise PermanentError(str(exc)) from exc
        finally:
            await _cleanup(job_dir)


# ====================================================================== reviewer
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(_test|\.test|\.spec|test_)[^/]*$")
_WEAKEN = re.compile(r"\bassert\b|expect\(|def test_|\bit\(|\btest\(")
_SKIP = re.compile(r"pytest\.mark\.skip|\.skip\(|\bxit\(|\bxdescribe\(|@unittest\.skip")


class Reviewer:
    role = "reviewer"
    description = ("Independent review: deterministic checks that block (pinning, suppressed "
                   "warnings, weakened tests, size) plus an advisory review by a local model.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        if ctx.task.step == "review_repository":
            return await asyncio.to_thread(self._review_repository, ctx)
        return await self._review_patch(ctx)

    async def _review_patch(self, ctx: AgentContext) -> dict[str, Any]:
        started, rctx = _repair(ctx)
        verification = ctx.require(VerificationReport)
        security = ctx.require(SecurityReport)
        job = _job(ctx, started.repair_job_id)
        diff = job.diff or ""
        stats = job.change_stats or {}
        added = _added_lines(diff)
        suppressed = [line.strip()[:80] for line in added if _SUPPRESS.search(line)]
        skipped = [line.strip()[:80] for line in added if _SKIP.search(line)]
        weakened = [f"{p}: {t.strip()[:60]}" for p, t in _removed_lines(diff)
                    if _TEST_PATH.search(p) and _WEAKEN.search(t)]
        touched = [line[6:] for line in diff.splitlines() if line.startswith("+++ b/")]
        allowed = {p for p in (rctx.finding.path, *rctx.related, *rctx.allowed_paths) if p}
        outside = [p for p in touched if p not in allowed and not _TEST_PATH.search(p)]
        review_patch = None
        py_ok = True
        py_reasons: list[str] = []
        if job.patch:
            from nexus.repair.edits import PatchResult
            from nexus.repair.improvements import changes_from_diff
            from nexus.repair.service import checked_clone
            from nexus.repair.test_validation import validate_python_test_patch

            originals: dict[str, str] = {}
            with contextlib.suppress(Exception):
                clone = await checked_clone(ctx.settings, rctx)
                clone_root = clone.resolve()
                for fp in job.patch:
                    orig_file = (clone / str(fp)).resolve()
                    if orig_file.is_relative_to(clone_root) and orig_file.is_file():
                        originals[str(fp)] = orig_file.read_text(encoding="utf-8", errors="replace")
            review_patch = PatchResult(
                changes_from_diff(diff), dict(job.patch or {}), diff, originals
            )
            py_ok, py_reasons = validate_python_test_patch(
                review_patch,
                require_new_tests=(rctx.job_kind == "improvement" and rctx.category == "tests"),
            )
        checks = [
            ReviewCheck(name="pinned", ok=verification.diff_hash == job.diff_hash
                        == security.diff_hash, detail="the verified, security-checked and "
                        "stored patch are the same"),
            ReviewCheck(name="verified", ok=verification.passed and verification.target_fixed,
                        detail=verification.problems or "the finding is gone, nothing new"),
            ReviewCheck(name="security", ok=security.verdict != "fail",
                        detail="; ".join(security.issues[:3]) or "no security concerns"),
            ReviewCheck(name="no_suppression", ok=not suppressed,
                        detail="; ".join(suppressed[:3]) or "no warnings silenced"),
            ReviewCheck(name="tests_intact", ok=not (weakened or skipped) and py_ok,
                        detail="; ".join((weakened + skipped + py_reasons)[:3])
                        or "no tests removed, nested, or skipped"),
            ReviewCheck(name="size", ok=int(stats.get("files", 0)) <= HARD_MAX_FILES
                        and int(stats.get("lines", 0)) <= HARD_MAX_LINES,
                        detail=f"{stats.get('files', '?')} files, {stats.get('lines', '?')} "
                        "lines"),
            ReviewCheck(name="scope", ok=not outside, blocking=False,
                        detail="touches " + ", ".join(outside[:3]) if outside else
                        "only the finding's file(s)"),
        ]
        if rctx.job_kind == "improvement" and rctx.improvement:
            from nexus.repair.edits import PatchResult
            from nexus.repair.improvements import (
                ImprovementCandidate,
                changes_from_diff,
                has_duplicate_patch,
                validate_meaningful_improvement_diff,
            )

            imp = rctx.improvement
            cand = ImprovementCandidate(
                actionable=True,
                category=str(imp.get("category") or rctx.category),
                title=str(imp.get("title") or rctx.finding.rule),
                target_path=str(imp.get("target_path") or rctx.finding.path or ""),
                expected_benefit=str(imp.get("expected_benefit") or rctx.finding.message),
                scope_paths=tuple(imp.get("scope_paths") or rctx.allowed_paths or ()),
                rationale=str(imp.get("rationale") or ""),
                subject_key=str(imp.get("subject_key") or rctx.fingerprint),
            )
            imp_patch = review_patch or PatchResult(
                changes_from_diff(diff), dict(job.patch or {}), diff
            )
            meaningful_ok, why_not = validate_meaningful_improvement_diff(imp_patch, cand)
            checks.append(ReviewCheck(
                name="meaningful",
                ok=meaningful_ok,
                blocking=True,
                detail="; ".join(why_not[:3]) or "scoped, non-trivial improvement",
            ))
            dup_patch, dup_why = has_duplicate_patch(
                ctx.db, rctx.repo_id, imp_patch, ignore_job_ids=(job.id,)
            )
            checks.append(ReviewCheck(
                name="not_duplicate",
                ok=not dup_patch,
                blocking=True,
                detail=dup_why or "no duplicate symbols or hunks from prior jobs",
            ))
        attempt = int(ctx.task.input.get("attempt", 1))
        concerns: list[str] = []
        model, independent = None, None
        blocking_failed = [c for c in checks if c.blocking and not c.ok]
        if blocking_failed:
            concerns = [f"[{c.name}] {c.detail}" for c in blocking_failed][:8]
        elif _ai_allowed(ctx):
            concerns, model = await self._ai_review(ctx, rctx, job)
            independent = model is not None and model != job.model
        verdict = "request_changes" if blocking_failed else "comment" if concerns else "approve"
        ctx.send(ReviewVerdict(subject="patch", verdict=verdict, checks=checks,
                               repair_job_id=job.id, diff_hash=job.diff_hash, ai_model=model,
                               independent_model=independent, concerns=concerns),
                 key=f"a{attempt}")
        return {"verdict": verdict, "failed": [c.name for c in blocking_failed],
                "concerns": concerns[:5]}

    @staticmethod
    async def _ai_review(ctx: AgentContext, rctx: Any, job: RepairJob) -> tuple[list[str],
                                                                                 str | None]:
        if rctx.job_kind == "improvement":
            imp = dict(rctx.improvement or {})
            expected_benefit = str(
                imp.get("expected_benefit") or job.benefit or rctx.finding.message or ""
            )[:400]
            rationale = str(imp.get("rationale") or "")[:300]
            prompt = (
                "You are reviewing a scoped autonomous repository improvement. Reply with JSON "
                '{"verdict": "approve" | "request_changes", "concerns": [short strings]}. '
                "Evaluate whether the diff genuinely delivers the stated expected benefit, "
                "stays strictly within scope, and avoids speculative, cosmetic-only, or "
                "test-weakening changes. Request changes for any concrete flaw or "
                "hollow change.\n\n"
                f"Improvement ({rctx.category}): {rctx.finding.rule} at "
                f"{rctx.finding.path or 'repository'}\n"
                f"Expected benefit: {expected_benefit}\n"
                + (f"Rationale: {rationale}\n" if rationale else "")
                + f"Explanation given: {(job.explanation or '')[:400]}\n\nDiff:\n"
                + f"{(job.diff or '')[:6000]}"
            )
        else:
            prompt = ("You are reviewing a minimal automated fix. Reply with JSON "
                      '{"verdict": "approve" | "request_changes", "concerns": [short strings]}. '
                      "Request changes only for a concrete defect: the fix is wrong, incomplete, "
                      "changes behaviour beyond the finding, or hides the problem.\n\n"
                      f"Finding: {rctx.finding.tool} {rctx.finding.rule} at "
                      f"{rctx.finding.path}:{rctx.finding.line}: {rctx.finding.message[:300]}\n"
                      f"Explanation given: {(job.explanation or '')[:400]}\n\nDiff:\n"
                      f"{(job.diff or '')[:6000]}")
        request = AIRequest("review", prompt, complexity="medium",
                            privacy="private" if rctx.private else "public",
                            max_output_tokens=400, temperature=0.0, timeout_s=240,
                            exclude_models=(job.model,) if job.model else ())
        try:
            data, response = await generate_json(ctx.router(), request,
                                                 ("verdict", "concerns"), repo=rctx.full_name)
        except (RoutingFailure, ProviderError, StructuredOutputError) as exc:
            return [f"AI review unavailable ({exc.__class__.__name__})"], None
        concerns = [redact(str(c))[:200] for c in (data.get("concerns") or [])][:5]
        if str(data.get("verdict")) == "request_changes" and not concerns:
            concerns = ["the reviewing model asked for changes without a reason"]
        if str(data.get("verdict")) != "request_changes":
            concerns = []
        return concerns, response.model

    def _review_repository(self, ctx: AgentContext) -> dict[str, Any]:
        scan = ctx.latest(ScanReport)
        arch = ctx.latest(ArchitectureProfile)
        sec = ctx.latest(SecurityReport)
        ops = ctx.latest(DevOpsReport)
        checks: list[ReviewCheck] = []
        if scan is not None:
            complete = (scan.coverage or 0) >= 1 and scan.confidence == "high"
            checks.append(ReviewCheck(name="scan_complete", ok=complete, blocking=False,
                                      detail=f"result {scan.result}, coverage "
                                      f"{scan.coverage}, confidence {scan.confidence}"))
            if arch is not None and scan.head_sha and arch.head_sha:
                checks.append(ReviewCheck(
                    name="same_commit", ok=scan.head_sha == arch.head_sha, blocking=False,
                    detail="scan and architecture profile describe the same commit"
                    if scan.head_sha == arch.head_sha else
                    "the repository moved between the scan and the profile"))
        if arch is not None:
            has_tests = any(p.get("tests") for p in arch.projects)
            checks.append(ReviewCheck(name="tests_present", ok=has_tests, blocking=False,
                                      detail="test runner detected" if has_tests else
                                      "no test runner detected"))
            checks.append(ReviewCheck(name="ci_present", ok=bool(arch.ci), blocking=False,
                                      detail=", ".join(arch.ci) or "no CI workflows"))
        if ops is not None and ops.default_branch_ci:
            checks.append(ReviewCheck(name="ci_passing",
                                      ok=ops.default_branch_ci == "success", blocking=False,
                                      detail=f"latest default-branch run: "
                                      f"{ops.default_branch_ci}"))
        if sec is not None:
            checks.append(ReviewCheck(name="security", ok=sec.verdict == "pass",
                                      blocking=sec.verdict == "fail",
                                      detail="; ".join(sec.issues[:3]) or "no open issues"))
        failed = [c for c in checks if not c.ok]
        verdict = "request_changes" if any(c.blocking for c in failed) else \
            "comment" if failed else "approve"
        ctx.send(ReviewVerdict(subject="repository", verdict=verdict, checks=checks,
                               concerns=[c.detail for c in failed][:8]))
        return {"verdict": verdict, "checks": len(checks)}


# ====================================================================== devops
class DevOps:
    role = "devops"
    description = ("CI and delivery: reads CI configuration and results (read-only), and "
                   "routes an approved patch through the autonomy policy (keep, ask, publish).")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        if ctx.task.step == "inspect_ci":
            return await self._inspect_ci(ctx)
        return await self._route(ctx)

    async def _inspect_ci(self, ctx: AgentContext) -> dict[str, Any]:
        repo = _repo(ctx)
        reader = await ctx.services.reader()
        names: list[str] = []
        listing = await reader.get_json(f"/repos/{repo.full_name}/contents/.github/workflows",
                                        allow=(404,))
        if isinstance(listing, list):
            names = sorted(str(i.get("name")) for i in listing if isinstance(i, dict))
        latest = None
        if names and repo.default_branch:
            runs = await reader.get_json(f"/repos/{repo.full_name}/actions/runs",
                                         params={"branch": repo.default_branch,
                                                 "per_page": 1}, allow=(404,))
            items = (runs or {}).get("workflow_runs") or [] if isinstance(runs, dict) else []
            if items:
                latest = str(items[0].get("conclusion") or items[0].get("status"))
        ctx.send(DevOpsReport(repository=repo.full_name, subject="repository", status="ok",
                              ci_workflows=names, default_branch_ci=latest))
        return {"workflows": len(names), "latest": latest}

    async def _route(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.github.client import GitHubError
        from nexus.repair.service import (
            RepairOutcome,
            _set_finding,
            _update,
            hold_push,
            record_proposal,
            route_proposal,
        )

        started, rctx = _repair(ctx)
        review = ctx.require(ReviewVerdict)
        security = ctx.require(SecurityReport)
        job = _job(ctx, started.repair_job_id)
        if job.status != "verifying":  # already routed before a crash: report, never repeat
            ctx.send(DevOpsReport(repository=rctx.full_name, subject="patch",
                                  status=job.status, outcome={"job_id": job.id,
                                                              "status": job.status,
                                                              "pr_url": job.pr_url}))
            return {"status": job.status, "resumed": True}
        if review.verdict == "request_changes" or security.verdict == "fail" or \
                review.diff_hash != job.diff_hash:
            why = [f"{c.name}: {c.detail}" for c in review.checks if c.blocking and not c.ok]
            if not why and security.issues:
                why = [f"security: {'; '.join(security.issues[:3])}"]
            reason = ("held for a person: " + "; ".join(why or ["security"]))[:500]
            _update(ctx.db, job.id, status="blocked", error=reason)
            _set_finding(ctx.db, started.finding_id, "open")
            ctx.send(DevOpsReport(repository=rctx.full_name, subject="patch", status="blocked",
                                  outcome={"job_id": job.id, "reasons": [reason]}))
            return {"status": "blocked"}
        risk = record_proposal(ctx.db, job.id, dict(job.verification or {}))
        eff = WritePolicy(ctx.settings, ctx.db).autonomy.effective(rctx.full_name)
        authorized = eff.write_authorized or eff.branch_push_authorized
        stats = job.change_stats or {}
        try:
            writer = await ctx.services.writer() if authorized else None
            reader = await ctx.services.reader() if authorized else None
            outcome = await route_proposal(
                ctx.settings, ctx.db, rctx, started.finding_id, job.id,
                RepairOutcome(job.id, "proposed"), risk=risk, files=int(stats.get("files", 0)),
                lines=int(stats.get("lines", 0)), writer=writer, reader=reader)
        except GitHubError as exc:
            note = hold_push(ctx.db, rctx.full_name, job.id, exc)
            if note is None:
                raise
            outcome = RepairOutcome(job.id, "proposed", risk.tier, reasons=[note])
        ctx.send(DevOpsReport(repository=rctx.full_name, subject="patch", status=outcome.status,
                              outcome=outcome.to_dict()))
        return {"status": outcome.status, "reasons": outcome.reasons[:2]}


# ====================================================================== documentation
class Documentation:
    role = "documentation"
    description = ("Writes the goal's report from every agent's messages and records what "
                   "was learned in long-term memory.")

    async def run(self, ctx: AgentContext) -> dict[str, Any]:
        return await asyncio.to_thread(self._write, ctx)

    def _write(self, ctx: AgentContext) -> dict[str, Any]:
        from nexus.agents.messages import decode

        with ctx.db.session() as s:
            rows = [(m.sender_role, m.type, dict(m.payload)) for m in s.scalars(
                select(AgentMessage).where(AgentMessage.goal_id == ctx.task.goal_id).order_by(
                    AgentMessage.id))]
        messages: list[tuple[str, AnyMessage]] = [(r, decode(t, p)) for r, t, p in rows]
        lines = [f"# {ctx.task.goal_kind.replace('_', ' ').title()}: {ctx.target}", "",
                 f"Goal {ctx.task.goal_id}, written {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by "
                 "the documentation agent from the agents' messages.", ""]
        for role, msg in messages:
            lines += [f"## {type(msg).__name__} (from {role})", "", "```json",
                      redact(json.dumps(msg.model_dump(mode="json"), indent=2))[:6000], "```",
                      ""]
        out_dir = ctx.settings.data_dir / "reports" / "agents"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"goal-{ctx.task.goal_id}-{ctx.task.goal_kind}.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        stored = self._remember(ctx, [m for _, m in messages])
        ctx.send(DocReport(path=str(path), memory_entries=stored))
        return {"path": str(path), "messages": len(messages), "memory": stored}

    @staticmethod
    def _remember(ctx: AgentContext, messages: list[AnyMessage]) -> int:
        from nexus.memory.service import remember_goal

        return remember_goal(ctx.settings, ctx.db, ctx.task.goal_id, ctx.task.goal_kind,
                             ctx.target, messages)


AGENTS: dict[str, Any] = {cls.role: cls() for cls in (
    Manager, Research, Analyst, Architect, Security, Developer, Tester, Reviewer, DevOps,
    Documentation)}

ROLE_TITLES = {"manager": "Manager", "research": "Research", "architect": "Architect",
               "analyst": "Repository analyst", "developer": "Developer", "tester": "Tester",
               "security": "Security", "reviewer": "Independent reviewer", "devops": "DevOps",
               "documentation": "Documentation"}
