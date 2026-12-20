"""Structured contribution & cycle reports (Markdown + Email/Telegram summaries)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus.config import Settings
from nexus.db.models import (
    AIUsage,
    Approval,
    AuditLog,
    CycleRun,
    DiscoveryRun,
    Job,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.notify.service import Category, Channel, Event, Severity, notify
from nexus.redaction import MASK, redact
from nexus.timeutil import fmt_ist

_URL_SECRET_RE = re.compile(r"(https?://[^:/@\s]+:)[^@\s]+(@)", re.I)
_ENV_SECRET_NAMES = (
    "NEXUS_GITHUB_TOKEN",
    "NEXUS_GITHUB_CLONE_TOKEN",
    "NEXUS_GITHUB_READ_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "NEXUS_SMTP_PASSWORD",
    "NEXUS_TELEGRAM_BOT_TOKEN",
    "NEXUS_API_TOKEN",
)


def sanitize_text(text: str, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Apply standard credential redaction plus URL userinfo and active secret-env/keyring mask."""
    from nexus.ai import keys as _keys_mod

    cleaned = redact(str(text))
    cleaned = _URL_SECRET_RE.sub(rf"\1{MASK}\2", cleaned)
    candidates = [os.environ.get(name, "").strip() for name in _ENV_SECRET_NAMES]
    for name in _ENV_SECRET_NAMES:
        kr = (_keys_mod._keyring_get(name) or "").strip()  # noqa: SLF001
        if kr:
            candidates.append(kr)
    candidates.extend(s.strip() for s in extra_secrets if s)
    for secret_val in candidates:
        if len(secret_val) >= 8 and secret_val in cleaned:
            cleaned = cleaned.replace(secret_val, MASK)
    return cleaned


@dataclass(frozen=True)
class ContributionReport:
    run_id: int | None
    window_start: str
    window_end: str
    repositories_analyzed: list[dict[str, Any]] = field(default_factory=list)
    opportunities_identified: list[dict[str, Any]] = field(default_factory=list)
    changes_made: list[dict[str, Any]] = field(default_factory=list)
    tests_executed: list[dict[str, Any]] = field(default_factory=list)
    pushed_branches: list[dict[str, Any]] = field(default_factory=list)
    skipped_or_blocked: list[dict[str, Any]] = field(default_factory=list)
    repositories_discovered: list[dict[str, Any]] = field(default_factory=list)
    scan_counts: dict[str, int] = field(default_factory=dict)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    provider_usage: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "repositories_discovered": self.repositories_discovered,
            "scan_counts": self.scan_counts,
            "repositories_analyzed": self.repositories_analyzed,
            "opportunities_identified": self.opportunities_identified,
            "changes_made": self.changes_made,
            "tests_executed": self.tests_executed,
            "pushed_branches": self.pushed_branches,
            "pending_approvals": self.pending_approvals,
            "provider_usage": self.provider_usage,
            "skipped_or_blocked": self.skipped_or_blocked,
        }


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _branch_url(repo: str, branch: str) -> str:
    return f"https://github.com/{repo}/tree/{branch}"


def build_contribution_report(
    db: Database,
    settings: Settings,
    *,
    run_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> ContributionReport:
    """Build a sanitized report of analysis, improvements, changes, tests, pushes, and blocks."""
    _ = settings
    now = (_utc(until) or datetime.now(UTC)).astimezone(UTC)
    since_utc = _utc(since)
    window_start = since_utc.astimezone(UTC) if since_utc is not None else None
    window_end = now

    with db.session() as s:
        if run_id is not None and window_start is None:
            cycle = s.get(CycleRun, run_id)
            if cycle is not None:
                c_start = _utc(cycle.started_at)
                c_end = _utc(cycle.finished_at)
                window_start = (
                    (c_start - timedelta(seconds=5)).astimezone(UTC)
                    if c_start
                    else (now - timedelta(hours=24))
                )
                window_end = (c_end + timedelta(seconds=5)).astimezone(UTC) if c_end else now
        if window_start is None:
            window_start = now - timedelta(hours=24)

        repos = {r.id: r.full_name for r in s.scalars(select(Repository))}

        discovery_runs = list(
            s.scalars(
                select(DiscoveryRun)
                .where(DiscoveryRun.started_at >= window_start)
                .order_by(DiscoveryRun.id)
            )
        )
        repositories_discovered: list[dict[str, Any]] = []
        for dr in discovery_runs:
            d_time = _utc(dr.finished_at or dr.started_at)
            if d_time and d_time > window_end:
                continue
            repositories_discovered.append({
                "run_id": dr.id,
                "status": dr.status,
                "repos_seen": dr.repos_seen,
                "repos_new": dr.repos_new,
                "repos_missing": dr.repos_missing,
                "error": sanitize_text(dr.error)[:200] if dr.error else None,
            })

        scans = list(
            s.scalars(
                select(RepositoryScan)
                .where(RepositoryScan.started_at >= window_start)
                .order_by(RepositoryScan.id)
            )
        )
        repositories_analyzed: list[dict[str, Any]] = []
        seen_scan_repos: set[str] = set()
        failed_scan_entries: list[dict[str, Any]] = []
        scan_counts: dict[str, int] = {}
        for sc in scans:
            sc_time = _utc(sc.finished_at or sc.started_at)
            if sc_time and sc_time > window_end:
                continue
            scan_counts[sc.status] = scan_counts.get(sc.status, 0) + 1
            rname = repos.get(sc.repository_id, f"repo#{sc.repository_id}")
            seen_scan_repos.add(rname)
            summary = dict(sc.summary or {})
            sc_error = sanitize_text(sc.error or "")[:240] if sc.error else None
            repositories_analyzed.append({
                "repository": rname,
                "scan_id": sc.id,
                "status": sc.status,
                "health_score": sc.health_score,
                "coverage": summary.get("coverage"),
                "head_sha": sc.head_sha,
                "error": sc_error,
            })
            if sc.status == "failed":
                failed_scan_entries.append({
                    "source": "scan_failed",
                    "scan_id": sc.id,
                    "repository": rname,
                    "status": sc.status,
                    "reason": sc_error or "repository scan failed",
                })

        # Findings detected in this window + improvements considered/selected
        findings = list(
            s.scalars(
                select(ScanFinding)
                .where(ScanFinding.first_seen_at >= window_start)
                .order_by(ScanFinding.id)
            )
        )
        opportunities_identified: list[dict[str, Any]] = []
        for f in findings:
            f_time = _utc(f.first_seen_at)
            if f_time and f_time > window_end:
                continue
            opportunities_identified.append({
                "kind": "defect_finding",
                "repository": repos.get(f.repository_id, f"repo#{f.repository_id}"),
                "finding_id": f.id,
                "tool": f.tool,
                "rule": f.rule,
                "severity": f.severity,
                "confidence": f.confidence,
                "path": f.path,
                "line": f.line,
                "summary": sanitize_text(f.message)[:180],
            })

        repair_jobs = list(
            s.scalars(
                select(RepairJob)
                .where(RepairJob.updated_at >= window_start)
                .order_by(RepairJob.id)
            )
        )
        changes_made: list[dict[str, Any]] = []
        tests_executed: list[dict[str, Any]] = []
        pushed_branches: list[dict[str, Any]] = []
        skipped_or_blocked: list[dict[str, Any]] = list(failed_scan_entries)

        for rj in repair_jobs:
            rj_time = _utc(rj.updated_at)
            if rj_time and rj_time > window_end:
                continue
            rname = repos.get(rj.repository_id, f"repo#{rj.repository_id}")
            if rname not in seen_scan_repos:
                seen_scan_repos.add(rname)
            gate = dict(rj.gate or {})
            kind = rj.job_kind or "defect"
            if kind == "improvement":
                opportunities_identified.append({
                    "kind": "improvement",
                    "repository": rname,
                    "job_id": rj.id,
                    "category": str(gate.get("category") or "improve"),
                    "title": sanitize_text(str(gate.get("title") or "improvement"))[:120],
                    "benefit": sanitize_text(str(rj.benefit or rj.explanation or ""))[:240],
                    "status": rj.status,
                })

            stats = dict(rj.change_stats or {})
            if rj.diff_hash or rj.patch:
                changes_made.append({
                    "job_id": rj.id,
                    "repository": rname,
                    "job_kind": kind,
                    "status": rj.status,
                    "explanation": sanitize_text(rj.explanation or "")[:240],
                    "benefit": sanitize_text(rj.benefit or "")[:240] if rj.benefit else None,
                    "files": sorted((rj.patch or {}).keys())[:10],
                    "file_count": int(stats.get("files", len(rj.patch or {}))),
                    "line_count": int(stats.get("lines", 0)),
                    "diff_hash": rj.diff_hash,
                })

            ver = dict(rj.verification or {})
            if ver.get("checks") or "passed" in ver:
                checks_summary = [
                    {
                        "name": str(c.get("name") or ""),
                        "status": str(c.get("status") or ""),
                        "exit_code": c.get("exit_code"),
                    }
                    for c in (ver.get("checks") or [])
                    if isinstance(c, dict)
                ]
                tests_executed.append({
                    "job_id": rj.id,
                    "repository": rname,
                    "passed": bool(ver.get("passed")),
                    "target_fixed": bool(ver.get("target_fixed")),
                    "introduced_count": len(ver.get("introduced") or []),
                    "checks": checks_summary,
                    "failure_reasons": [
                        sanitize_text(str(r))[:180]
                        for r in (ver.get("failure_reasons") or [])[:5]
                    ],
                })

            if rj.branch and rj.head_sha:
                snap = dict(rj.branch_push_policy_snapshot or {})
                rv = snap.get("remote_verification")
                rv_dict = dict(rv) if isinstance(rv, dict) else {}
                pushed_branches.append({
                    "job_id": rj.id,
                    "repository": rname,
                    "branch": rj.branch,
                    "commit_sha": rj.head_sha,
                    "branch_url": _branch_url(rname, rj.branch),
                    "pr_number": rj.pr_number,
                    "pr_url": rj.pr_url,
                    "status": rj.status,
                    "remote_verified": bool(rv_dict.get("remote_verified")),
                    "remote_sha": rv_dict.get("remote_sha"),
                    "remote_diff_matched": bool(rv_dict.get("diff_matched")),
                })

            if rj.status in ("blocked", "skipped", "failed", "uncertain", "rolled_back"):
                skipped_or_blocked.append({
                    "source": "repair_job",
                    "job_id": rj.id,
                    "repository": rname,
                    "status": rj.status,
                    "reason": sanitize_text(rj.error or rj.status)[:240],
                })

        # Include queued/failed/deferred/cancelled jobs and declined/blocked audit actions
        jobs = list(
            s.scalars(
                select(Job)
                .where(Job.updated_at >= window_start)
                .order_by(Job.id)
            )
        )
        for job in jobs:
            j_time = _utc(job.finished_at or job.updated_at)
            if j_time and j_time > window_end:
                continue
            if job.target and job.kind in ("scan", "repair") and job.target not in seen_scan_repos:
                seen_scan_repos.add(job.target)
                if job.kind == "scan" and job.status == "succeeded":
                    repositories_analyzed.append({
                        "repository": job.target,
                        "scan_id": None,
                        "status": job.status,
                        "health_score": (job.result or {}).get("health"),
                        "coverage": (job.result or {}).get("coverage"),
                        "head_sha": None,
                    })
            if job.status in ("failed", "cancelled") or (job.error and job.status == "queued"):
                skipped_or_blocked.append({
                    "source": f"job:{job.kind}",
                    "job_id": job.id,
                    "repository": job.target,
                    "status": job.status,
                    "reason": sanitize_text(job.error or job.status)[:240],
                })

        # Audit entries capturing declined improvements, push blocks, uncertain ops, and skips.
        # Widen the SQL ISO string prefilter by ±25h so records written with non-UTC offsets
        # (e.g. +05:30 across UTC midnight) aren't pruned before exact UTC comparison below.
        win_start_iso = (window_start - timedelta(hours=25)).astimezone(UTC).isoformat()
        win_end_iso = (window_end + timedelta(hours=25)).astimezone(UTC).isoformat()
        audits = list(
            s.scalars(
                select(AuditLog)
                .where(
                    AuditLog.created_at >= win_start_iso,
                    AuditLog.created_at <= win_end_iso,
                    AuditLog.action.in_((
                        "improvement.none",
                        "improvement.skipped",
                        "improvement.rejected",
                        "contribution.push_blocked",
                        "contribution.uncertain",
                        "cycle.skipped",
                        "cycle.recovery.skipped",
                    )),
                )
                .order_by(AuditLog.id)
            )
        )
        for ev in audits:
            try:
                ev_dt = datetime.fromisoformat(ev.created_at)
            except ValueError:
                ev_dt = None
            if ev_dt is None:
                continue
            ev_utc = (_utc(ev_dt) or window_start).astimezone(UTC)
            if ev_utc < window_start or ev_utc > window_end:
                continue
            details = dict(ev.details or {})
            reason = details.get("reason") or details.get("error") or ev.action
            skipped_or_blocked.append({
                "source": ev.action,
                "repository": ev.target,
                "status": ev.action.split(".")[-1],
                "reason": sanitize_text(str(reason))[:240],
            })

        pending_approvals: list[dict[str, Any]] = []
        for ap in s.scalars(
            select(Approval).where(Approval.status == "pending").order_by(Approval.id)
        ):
            pending_approvals.append({
                "approval_id": ap.id,
                "kind": ap.kind,
                "repository": ap.repository,
                "title": sanitize_text(ap.title)[:140],
                "risk_tier": ap.risk_tier,
                "branch": ap.branch,
            })

        usage_agg: dict[tuple[str, str], dict[str, Any]] = {}
        for row in s.scalars(
            select(AIUsage)
            .where(AIUsage.created_at >= window_start)
            .order_by(AIUsage.id)
        ):
            u_time = _utc(row.created_at)
            if u_time and u_time > window_end:
                continue
            key = (row.provider, row.model)
            bucket = usage_agg.setdefault(key, {
                "provider": row.provider,
                "model": row.model,
                "ok_calls": 0,
                "failed_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "last_error": None,
            })
            if row.ok:
                bucket["ok_calls"] += 1
            else:
                bucket["failed_calls"] += 1
                if row.error:
                    bucket["last_error"] = sanitize_text(row.error)[:160]
            bucket["input_tokens"] += int(row.input_tokens or 0)
            bucket["output_tokens"] += int(row.output_tokens or 0)
        provider_usage = list(usage_agg.values())

    return ContributionReport(
        run_id=run_id,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        repositories_analyzed=repositories_analyzed,
        opportunities_identified=opportunities_identified,
        changes_made=changes_made,
        tests_executed=tests_executed,
        pushed_branches=pushed_branches,
        skipped_or_blocked=skipped_or_blocked,
        repositories_discovered=repositories_discovered,
        scan_counts=scan_counts,
        pending_approvals=pending_approvals,
        provider_usage=provider_usage,
    )


def render_markdown(report: ContributionReport) -> str:
    """Render full redacted Markdown report covering all six contribution sections."""
    header = (
        f"# NEXUS Contribution Report (Cycle #{report.run_id})"
        if report.run_id is not None
        else "# NEXUS Contribution Report"
    )
    lines = [
        header,
        "",
        f"Window: {fmt_ist(datetime.fromisoformat(report.window_start))} -> "
        f"{fmt_ist(datetime.fromisoformat(report.window_end))}",
        "",
        "## Repositories discovered",
        "",
    ]
    if not report.repositories_discovered:
        lines.append("- None in this window.")
    for dr in report.repositories_discovered:
        err = f" (error: {dr['error']})" if dr.get("error") else ""
        lines.append(
            f"- Discovery #{dr['run_id']}: {dr['status']} "
            f"(seen={dr['repos_seen']}, new={dr['repos_new']}, missing={dr['repos_missing']}){err}"
        )

    lines += ["", "## Repositories analysed", ""]
    if report.scan_counts:
        counts_txt = ", ".join(f"{k}={v}" for k, v in sorted(report.scan_counts.items()))
        lines.append(f"Scan counts: {counts_txt}")
        lines.append("")
    if not report.repositories_analyzed:
        lines.append("- None in this window.")
    for item in report.repositories_analyzed:
        health = f", health {item['health_score']}" if item.get("health_score") is not None else ""
        cov = f", coverage {item['coverage']:.0%}" if item.get("coverage") is not None else ""
        lines.append(f"- {item['repository']}: {item['status']}{health}{cov}")

    lines += ["", "## Issues and improvement opportunities identified", ""]
    if not report.opportunities_identified:
        lines.append("- No open issues or actionable improvements identified.")
    for opp in report.opportunities_identified:
        if opp["kind"] == "defect_finding":
            loc = f"{opp.get('path') or '-'}:{opp.get('line') or '-'}"
            lines.append(
                f"- [defect:{opp['severity']}] {opp['repository']}: "
                f"{opp['tool']} {opp['rule']} ({loc}) — {opp['summary']}"
            )
        else:
            lines.append(
                f"- [improve:{opp['category']}] {opp['repository']}: "
                f"{opp['title']} ({opp['status']}) — Benefit: {opp['benefit']}"
            )

    lines += ["", "## Changes made", ""]
    if not report.changes_made:
        lines.append("- No code or documentation changes produced.")
    for ch in report.changes_made:
        files_s = ", ".join(ch["files"]) if ch["files"] else f"{ch['file_count']} file(s)"
        lines.append(
            f"- Job #{ch['job_id']} ({ch['job_kind']}, {ch['status']}) on {ch['repository']}: "
            f"{files_s} (+-{ch['line_count']} lines) — {ch['explanation']}"
        )

    lines += ["", "## Tests executed and results", ""]
    if not report.tests_executed:
        lines.append("- No verification test suite executed in this window.")
    for t in report.tests_executed:
        verdict = "PASSED" if t["passed"] else "FAILED"
        checks = ", ".join(
            f"{c['name']}={c['status']}(exit={c['exit_code']})"
            for c in t["checks"]
        ) or "none"
        extra = f" Failures: {'; '.join(t['failure_reasons'])}" if t["failure_reasons"] else ""
        lines.append(
            f"- Job #{t['job_id']} ({t['repository']}): {verdict} "
            f"(target_fixed={t['target_fixed']}, introduced={t['introduced_count']}; "
            f"checks: {checks}).{extra}"
        )

    lines += ["", "## Pushed branches and commits", ""]
    if not report.pushed_branches:
        lines.append("- No remote branch pushed.")
    for p in report.pushed_branches:
        pr = f", PR: {p['pr_url']}" if p.get("pr_url") else ""
        rv = (
            ", remote_verified=True"
            if p.get("remote_verified")
            else ", remote_verified=False"
        )
        lines.append(
            f"- Job #{p['job_id']} ({p['repository']}, {p['status']}): "
            f"branch `{p['branch']}`, commit `{p['commit_sha']}`{rv}, "
            f"URL: {p['branch_url']}{pr}"
        )

    lines += ["", "## Pending approvals", ""]
    if not report.pending_approvals:
        lines.append("- None.")
    for ap in report.pending_approvals:
        br = f" ({ap['branch']})" if ap.get("branch") else ""
        lines.append(
            f"- Approval #{ap['approval_id']} [{ap['kind']}, risk={ap.get('risk_tier') or '?'}] "
            f"{ap['repository']}{br}: {ap['title']}"
        )

    lines += ["", "## AI provider usage", ""]
    if not report.provider_usage:
        lines.append("- None recorded in this window.")
    for u in report.provider_usage:
        err = f", last_error={u['last_error']}" if u.get("last_error") else ""
        lines.append(
            f"- {u['provider']}/{u['model']}: ok={u['ok_calls']}, failed={u['failed_calls']}, "
            f"tokens={u['input_tokens']}in/{u['output_tokens']}out{err}"
        )

    lines += ["", "## Skipped or blocked operations", ""]
    if not report.skipped_or_blocked:
        lines.append("- None.")
    for sb in report.skipped_or_blocked:
        repo_part = f" [{sb['repository']}]" if sb.get("repository") else ""
        lines.append(f"- {sb['source']}{repo_part} ({sb['status']}): {sb['reason']}")

    lines.append("")
    return sanitize_text("\n".join(lines))


def _fit_line(label: str, body: str, budget: int) -> str:
    prefix = f"{label}: "
    if budget <= len(prefix):
        return (prefix + body)[: max(1, budget - 1)] + ("…" if budget > 1 else "")
    max_body = budget - len(prefix)
    if len(body) <= max_body:
        return prefix + body
    if max_body <= 1:
        return prefix + "…"
    return prefix + body[: max_body - 1] + "…"


def render_notification_summary(report: ContributionReport, *, limit: int = 1850) -> str:
    """Budget-aware multi-channel summary prioritizing pushed branches/SHAs and block reasons."""
    repos = ", ".join(r["repository"][:40] for r in report.repositories_analyzed[:6]) or "none"
    if len(report.repositories_analyzed) > 6:
        repos += f" (+{len(report.repositories_analyzed) - 6} more)"

    opps = "; ".join(
        f"{o['repository'][:36]}:{str(o.get('rule') or o.get('title') or '')[:45]}"
        for o in report.opportunities_identified[:4]
    ) or "none"
    if len(report.opportunities_identified) > 4:
        opps += f" (+{len(report.opportunities_identified) - 4} more)"

    changes = "; ".join(
        f"#{c['job_id']} {c['repository'][:36]} ({c['file_count']}f/{c['line_count']}L: "
        f"{c['explanation'][:45]})"
        for c in report.changes_made[:3]
    ) or "none"

    tests = "; ".join(
        f"#{t['job_id']} {'PASS' if t['passed'] else 'FAIL'} ["
        + ", ".join(f"{c['name']}={c['status']}" for c in t["checks"][:3])
        + "]"
        for t in report.tests_executed[:3]
    ) or "none"

    pushes = "; ".join(
        f"{p['repository']} commit {p['commit_sha'][:12]} ({p['commit_sha']}) -> {p['branch_url']}"
        + (" [verified]" if p.get("remote_verified") else "")
        for p in report.pushed_branches[:3]
    ) or "none"

    blocks = "; ".join(
        f"{sb.get('repository') or sb['source']}: {sb['reason'][:75]}"
        for sb in report.skipped_or_blocked[:4]
    ) or "none"

    raw_sections = [
        ("Repos analysed", sanitize_text(repos)),
        ("Identified", sanitize_text(opps)),
        ("Changes made", sanitize_text(changes)),
        ("Tests", sanitize_text(tests)),
        ("Pushed", sanitize_text(pushes)),
        ("Skipped/blocked", sanitize_text(blocks)),
    ]
    lines = [f"{lbl}: {val}" for lbl, val in raw_sections]
    full_text = "\n".join(lines)
    if len(full_text) <= limit:
        return full_text

    # Preserve Pushed and Skipped/blocked lines first; squeeze earlier sections proportionally.
    newlines_cost = len(lines) - 1
    pushed_line = lines[4]
    blocked_line = lines[5]
    priority_cost = len(pushed_line) + len(blocked_line) + newlines_cost
    min_summary_floor = 120
    if limit - priority_cost < min_summary_floor:
        # Extreme small limit: compact Skipped/blocked while keeping Pushed intact if possible.
        avail_for_priority = max(20, limit - min_summary_floor - newlines_cost)
        if len(pushed_line) + len(blocked_line) > avail_for_priority:
            rem_block = max(24, avail_for_priority - len(pushed_line))
            blocked_line = _fit_line("Skipped/blocked", raw_sections[5][1], rem_block)
            if len(pushed_line) + len(blocked_line) > avail_for_priority:
                pushed_line = _fit_line(
                    "Pushed", raw_sections[4][1], max(24, avail_for_priority - len(blocked_line))
                )
        priority_cost = len(pushed_line) + len(blocked_line) + newlines_cost

    summary_budget = max(40, limit - priority_cost)
    earlier = raw_sections[:4]
    weights = [max(len(f"{lbl}: {val}"), 18) for lbl, val in earlier]
    total_w = sum(weights) or 1
    fitted_earlier: list[str] = []
    for idx, (lbl, val) in enumerate(earlier):
        if idx < 3:
            share = max(16, int(summary_budget * weights[idx] / total_w))
        else:
            share = max(16, summary_budget - sum(len(x) for x in fitted_earlier))
        fitted_earlier.append(_fit_line(lbl, val, share))

    result = "\n".join([*fitted_earlier, pushed_line, blocked_line])
    if len(result) <= limit:
        return result
    # Final clamp only on earlier sections if rounding pushed total a few chars over limit.
    over = len(result) - limit
    for idx in range(3, -1, -1):
        if over <= 0:
            break
        lbl, val = raw_sections[idx]
        cur_len = len(fitted_earlier[idx])
        shrink = min(over, max(0, cur_len - len(lbl) - 4))
        if shrink > 0:
            fitted_earlier[idx] = _fit_line(lbl, val, cur_len - shrink)
            over -= shrink
    result = "\n".join([*fitted_earlier, pushed_line, blocked_line])
    return result if len(result) <= limit else result[: max(1, limit - 1)] + "…"


def write_contribution_report(
    settings: Settings,
    report: ContributionReport,
    *,
    run_id: int | None = None,
) -> Path:
    """Persist the sanitized Markdown contribution report under data_dir/reports/cycles."""
    out_dir = settings.data_dir / "reports" / "cycles"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"cycle-{run_id}.md" if run_id is not None else "latest.md"
    path = out_dir / name
    path.write_text(render_markdown(report), encoding="utf-8")
    return path


def send_contribution_report(
    db: Database,
    settings: Settings,
    report: ContributionReport,
    *,
    title: str | None = None,
    severity: Severity = Severity.INFO,
    channels: Mapping[str, Channel] | None = None,
    deliver: bool = True,
    always_to: tuple[str, ...] = ("email", "telegram"),
    dedupe_key: str | None = None,
) -> int | None:
    """Send a contribution report notification via email and Telegram through nexus.notify."""
    heading = title or (
        f"NEXUS contribution report (cycle #{report.run_id})"
        if report.run_id is not None
        else "NEXUS contribution report"
    )
    body = render_notification_summary(report)
    key = dedupe_key or (
        f"contribution-report:cycle-{report.run_id}"
        if report.run_id is not None
        else f"contribution-report:{report.window_end}"
    )
    return notify(
        db,
        settings,
        Event(
            Category.CYCLE_COMPLETED,
            severity,
            sanitize_text(heading),
            body,
            source="report",
            dedupe_key=key,
            always_to=always_to,
        ),
        channels=channels,
        deliver=deliver,
    )
