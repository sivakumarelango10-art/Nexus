"""`nexus` command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from nexus import __version__, audit
from nexus.config import PROJECT_ROOT, Settings
from nexus.db.models import Repository
from nexus.db.session import Database
from nexus.db.validators import UNICODE_WHITESPACE_STR
from nexus.github.auth import CredentialError, resolve_read_credential, resolve_write_credential
from nexus.github.client import GitHubClient
from nexus.inventory.service import run_discovery
from nexus.logging_setup import configure_logging
from nexus.redaction import redact

log = logging.getLogger("nexus")

# `nexus health-check` exit code when it could not check (database not ready, a check failed):
# not the same as "healthy" (0), and not a sign of corruption.
HEALTH_NOT_CHECKED = 5


def _client(settings: Settings) -> GitHubClient:
    credential = resolve_read_credential(settings.github_auth_mode, os.environ)
    return GitHubClient(credential, settings.github_api_url, settings.http_timeout_s)


async def _status(settings: Settings) -> int:
    async with _client(settings) as client:
        login = await client.authenticated_login()
        core = await client.rate_limit()
    reset = core.get("reset")
    print(f"NEXUS AI {__version__}")
    print(f"  auth mode      : {client.credential.mode.value}")
    print(f"  login          : {login or '(anonymous - public repositories only)'}")
    print(f"  expected owner : {settings.github_owner}")
    print(f"  rate limit     : {core.get('remaining')}/{core.get('limit')}"
          + (f" (resets {datetime.fromtimestamp(reset, UTC):%H:%M} UTC)" if reset else ""))
    print(f"  database       : {settings.database_url}")
    if login and login.lower() != settings.github_owner.lower():
        print("  WARNING: authenticated login differs from NEXUS_GITHUB_OWNER", file=sys.stderr)
        return 2
    return 0


async def _discover(settings: Settings, db: Database, enrich: bool, max_enrich: int | None) -> int:
    async with _client(settings) as client:
        result = await run_discovery(
            db, client, settings.github_owner, enrich=enrich, max_enrich=max_enrich,
            rate_reserve=settings.rate_limit_reserve,
        )
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.status in ("succeeded", "partial", "empty") else 1


def _inventory(db: Database, as_json: bool) -> int:
    with db.session() as s:
        repos = s.scalars(select(Repository).order_by(Repository.full_name)).all()
    if as_json:
        rows = [
            {"full_name": r.full_name, "visibility": r.visibility, "language": r.primary_language,
             "category": r.category, "class": r.effective_class, "access": r.access_status,
             "enrichment": r.enrichment_status, "open_prs": r.open_pr_count,
             "open_issues": r.open_issues, "branches": r.branch_count,
             "workflows": r.workflow_count, "protected": r.default_branch_protected,
             "last_commit_at": r.last_commit_at.isoformat() if r.last_commit_at else None}
            for r in repos
        ]
        print(json.dumps(rows, indent=2))
        return 0
    header = f"{'REPOSITORY':<42} {'VIS':<7} {'LANGUAGE':<12} {'CATEGORY':<20} {'CLASS':<19} "
    header += f"{'PR':>3} {'ISS':>4} {'BR':>3} {'WF':>3}  ENRICH"
    print(header)
    print("-" * len(header))

    def n(v: int | None) -> str:
        return "?" if v is None else str(v)

    for r in repos:
        name = r.full_name if r.access_status == "accessible" else f"{r.full_name} (missing)"
        print(f"{name[:42]:<42} {r.visibility[:7]:<7} {(r.primary_language or '-')[:12]:<12} "
              f"{r.category[:20]:<20} {r.effective_class[:19]:<19} {n(r.open_pr_count):>3} "
              f"{n(r.open_issues):>4} {n(r.branch_count):>3} {n(r.workflow_count):>3}  "
              f"{r.enrichment_status}")
    print(f"\n{len(repos)} repositories")
    return 0


def _keys(settings: Settings, action: str, name: str | None) -> int:
    import getpass

    from nexus.ai.keys import (
        GITHUB_TOKEN_ROLES,
        SLOTS,
        keyring_delete,
        keyring_set,
        load_slots,
        resolve_secret,
    )
    from nexus.notify.channels import SECRET_NAMES
    from nexus.research import KEY_NAME as SEARCH_KEY
    from nexus.voice.service import KEY_NAME as VOICE_KEY

    single = {VOICE_KEY: "voice", SEARCH_KEY: "web search"}
    github_names = set(GITHUB_TOKEN_ROLES)
    valid = {f"{p.upper()}_API_KEY_{i:02d}" for p, n in SLOTS.items() for i in range(1, n + 1)}
    valid |= set(SECRET_NAMES) | github_names | set(single)
    if action == "list":
        configured = {s.env_name: s for s in load_slots(settings.env)}
        from nexus.notify.channels import secret

        for slot_name in sorted(valid):
            slot = configured.get(slot_name)
            state = f"set ({slot.source}, group={slot.quota_group})" if slot else "-"
            if slot_name in github_names:
                val, src = resolve_secret(slot_name, os.environ)
                role = GITHUB_TOKEN_ROLES[slot_name]
                state = f"set ({src}, role={role})" if val else "-"
            elif slot_name in SECRET_NAMES:
                state = "set" if secret(slot_name) else "-"
            elif slot_name in single:
                val, src = resolve_secret(slot_name, settings.env)
                state = f"set ({src}, {single[slot_name]})" if val else "-"
            print(f"{slot_name:<26} {state}")
        return 0
    if name not in valid:
        print(f"name must be one of: {', '.join(sorted(valid))}", file=sys.stderr)
        return 2
    if action == "delete":
        keyring_delete(name)
        print(f"{name} removed from Windows Credential Manager")
        return 0
    value = getpass.getpass(f"{name} (input hidden): ").strip()
    if not value:
        print("empty value, nothing stored", file=sys.stderr)
        return 2
    if name in github_names:
        others = [k for k in GITHUB_TOKEN_ROLES if k != name]
        for other in others:
            other_val, _ = resolve_secret(other, os.environ)
            if other_val and other_val == value:
                print(
                    f"conflicting GitHub credentials: {name} must not reuse the same token "
                    f"as {other}",
                    file=sys.stderr,
                )
                return 2
        if name == "NEXUS_GITHUB_TOKEN":
            for generic_var in ("GH_TOKEN", "GITHUB_TOKEN"):
                if (os.environ.get(generic_var) or "").strip() == value:
                    print(
                        f"conflicting GitHub credentials: {name} must not reuse the same token "
                        f"as {generic_var}",
                        file=sys.stderr,
                    )
                    return 2
    keyring_set(name, value)
    print(f"{name} stored in Windows Credential Manager")
    return 0


async def _ai(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.ai.benchmark import run_benchmark, save_report
    from nexus.ai.models import AIRequest
    from nexus.ai.router import AIRouter

    router = AIRouter(settings, db)
    if args.action == "status":
        print(json.dumps(await router.status(), indent=2))
        return 0
    if args.action == "ask":
        if not args.prompt:
            print("prompt required", file=sys.stderr)
            return 2
        from nexus.ai.models import RoutingFailure

        try:
            resp = await router.generate(AIRequest(
                "cli_ask", args.prompt, complexity=args.complexity,
                privacy="public" if args.public else "private"))
        except RoutingFailure as exc:
            print(str(exc), file=sys.stderr)
            if not args.public:
                print("private requests use local Ollama only; check `ollama list`, or pass "
                      "--public for a prompt that may go to a cloud provider", file=sys.stderr)
            return 1
        print(f"[{resp.provider}/{resp.model} {resp.latency_ms} ms]")
        print(resp.text)
        return 0
    results = []
    for provider in router.providers["ollama"]:
        for model in await provider.models():
            if "embed" in model:
                continue
            results += await run_benchmark(provider, model)
    report = settings.data_dir / "reports" / "ai_benchmark.json"
    save_report(results, report)
    for r in results:
        print(f"{r.provider}/{r.model:<28} {r.task:<16} {'PASS' if r.passed else 'FAIL'} "
              f"{r.latency_ms:>7} ms {r.error or ''}")
    print(f"report: {report}")
    return 0


async def _repair_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.ai.router import AIRouter
    from nexus.core.policy import PolicyViolation, WritePolicy
    from nexus.github.writer import GitHubWriter

    policy = WritePolicy(settings, db)
    try:
        policy.check_stop()
        if args.command == "repair":
            policy.check_operation("propose_patch", _full(settings, args.repo))
    except PolicyViolation as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    read_credential = resolve_read_credential(settings.github_auth_mode, os.environ)
    dry_run = args.command == "repair" and bool(args.dry_run)
    reader = GitHubClient(read_credential, settings.github_api_url, settings.http_timeout_s)
    writer: GitHubWriter | None = None
    if not dry_run:
        credential = resolve_write_credential(settings.github_auth_mode, os.environ)
        writer = GitHubWriter(credential, policy, db, settings.github_api_url)
    async with reader:
        if writer is not None:
            async with writer:
                login = await writer.login()
                if login.lower() != settings.github_owner.lower():
                    print(
                        f"authenticated as {login}, expected {settings.github_owner}",
                        file=sys.stderr,
                    )
                    return 2
                router = AIRouter(settings, db)
                return await _dispatch_repair_cmd(
                    settings, db, args, writer=writer, reader=reader, router=router
                )
        login = await reader.authenticated_login() or ""
        if login and login.lower() != settings.github_owner.lower():
            print(f"authenticated as {login}, expected {settings.github_owner}", file=sys.stderr)
            return 2
        router = AIRouter(settings, db)
        return await _dispatch_repair_cmd(
            settings, db, args, writer=None, reader=None, router=router
        )


async def _dispatch_repair_cmd(
    settings: Settings,
    db: Database,
    args: argparse.Namespace,
    *,
    writer: Any,
    reader: Any,
    router: Any,
) -> int:
    from nexus.intelligence.scan_service import scan_repository
    from nexus.inventory.service import run_discovery
    from nexus.repair.fixture import ensure_fixture, seed_defect
    from nexus.repair.service import merge_approved_pr, repair_or_improve_repository

    async def repair(full_name: str, finding_id: int | None, dry: bool) -> dict[str, object]:
        fid, out = await repair_or_improve_repository(
            settings,
            db,
            full_name,
            finding_id=finding_id,
            router=router,
            writer=None if dry else writer,
            reader=None if dry else reader,
        )
        return {"finding_id": fid, "repository": full_name, **out.to_dict()}

    if args.command == "repair":
        result = await repair(_full(settings, args.repo), args.finding, args.dry_run)
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("status") in ("merged", "pr_opened", "proposed",
                                             "branch_pushed", "awaiting_approval",
                                             "no_worthwhile_improvement", "nothing_to_fix") else 1
    if args.command == "merge-pending":
        from nexus.db.models import RepairJob

        with db.session() as s:
            ids = list(s.scalars(select(RepairJob.id).where(RepairJob.status == "pr_opened")))
        for job_id in ids:
            out = await merge_approved_pr(settings, db, job_id, writer=writer, reader=reader)
            print(json.dumps(out.to_dict(), default=str))
        print(f"{len(ids)} open NEXUS PRs evaluated")
        return 0

    # fixture create | seed | e2e
    if not settings.fixture_mode_enabled:
        print("fixture mode is disabled (set NEXUS_FIXTURE_MODE_ENABLED=true)",
              file=sys.stderr)
        return 2
    full = settings.fixture_full_name
    created = await ensure_fixture(writer, reader, settings)
    print(f"fixture {full}: {'created (private)' if created else 'exists'}")
    if args.action == "create":
        return 0
    sha = await seed_defect(writer, settings)
    print(f"seeded known defect at {sha[:12]}")
    if args.action == "seed":
        return 0
    summary = await run_discovery(db, reader, settings.github_owner, enrich=True,
                                  rate_reserve=settings.rate_limit_reserve)
    print(f"inventory refreshed: {summary.status}, {summary.repos_seen} repositories")
    before = await asyncio.to_thread(scan_repository, settings, db, full)
    print(f"scan before: {before.status} health={before.health_score} {before.counts}")
    result = await repair(full, None, False)
    for _ in range(20):  # third-party checks (e.g. security apps) may still be running
        if result.get("status") != "pr_opened" or not result.get("job_id"):
            break
        await asyncio.sleep(15)
        merged = await merge_approved_pr(settings, db, int(str(result["job_id"])),
                                         writer=writer, reader=reader)
        result = {**result, **{k: v for k, v in merged.to_dict().items() if v is not None}}
    print(json.dumps(result, indent=2, default=str))
    after = await asyncio.to_thread(scan_repository, settings, db, full)
    print(f"scan after : {after.status} health={after.health_score} {after.counts}")
    report = settings.data_dir / "reports" / "fixture_e2e.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"before": before.to_dict(), "repair": result,
                                  "after": after.to_dict()}, indent=2, default=str),
                      encoding="utf-8")
    print(f"report: {report}")
    return 0 if result.get("status") == "merged" else 1


MAX_RESUME_REASON = 500


def _cli_resume(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    """Clear emergency STOP from the CLI only with explicit --confirm and valid --reason."""
    now_iso = datetime.now(UTC).isoformat()
    previous_stop = settings.stop_file.exists()
    confirm = bool(getattr(args, "confirm", False))

    def record(
        action: str,
        *,
        outcome: str,
        prev_stop: bool,
        resulting_stop: bool,
        confirm_val: bool,
        reason_val: str | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        details: dict[str, Any] = {
            "operation": "resume",
            "outcome": outcome,
            "previous_stop": prev_stop,
            "resulting_stop": resulting_stop,
            "confirm": confirm_val,
            "reason": redact(reason_val) if reason_val is not None else None,
            "authenticated_principal": "cli_local_operator",
            "request_source": "cli",
            "source_verified": True,
            "timestamp": now_iso,
        }
        if extra:
            details.update(extra)
        with db.session() as s:
            audit.append(s, "cli", action, None, details)

    if not confirm:
        record(
            "emergency.resume_rejected",
            outcome="missing_confirmation",
            prev_stop=previous_stop,
            resulting_stop=previous_stop,
            confirm_val=False,
            reason_val=None,
        )
        print(
            'error: explicit confirmation (--confirm) is required: '
            'nexus resume --reason "Reason for resuming" --confirm',
            file=sys.stderr,
        )
        return 2

    raw_reason = getattr(args, "reason", None)
    trimmed = raw_reason.strip(UNICODE_WHITESPACE_STR) if isinstance(raw_reason, str) else ""
    if not isinstance(raw_reason, str) or not trimmed:
        record(
            "emergency.resume_rejected",
            outcome="missing_reason",
            prev_stop=previous_stop,
            resulting_stop=previous_stop,
            confirm_val=True,
            reason_val=None,
        )
        print(
            'error: a non-empty --reason is required: '
            'nexus resume --reason "Reason for resuming" --confirm',
            file=sys.stderr,
        )
        return 2
    if len(trimmed) > MAX_RESUME_REASON:
        record(
            "emergency.resume_rejected",
            outcome="reason_too_long",
            prev_stop=previous_stop,
            resulting_stop=previous_stop,
            confirm_val=True,
            reason_val=None,
            extra={"reason_length": len(trimmed)},
        )
        print(
            f"error: --reason must be at most {MAX_RESUME_REASON} characters",
            file=sys.stderr,
        )
        return 2

    safe_reason = redact(trimmed)
    if not previous_stop:
        record(
            "emergency.resume_noop",
            outcome="already_resumed",
            prev_stop=False,
            resulting_stop=False,
            confirm_val=True,
            reason_val=safe_reason,
        )
        print("NEXUS was already resumed (STOP inactive)")
        return 0

    record(
        "emergency.resume_requested",
        outcome="requested",
        prev_stop=True,
        resulting_stop=True,
        confirm_val=True,
        reason_val=safe_reason,
    )
    try:
        settings.stop_file.unlink(missing_ok=True)
    except OSError as exc:
        stopped_after = settings.stop_file.exists()
        record(
            "emergency.resume_failed",
            outcome="failed",
            prev_stop=True,
            resulting_stop=stopped_after,
            confirm_val=True,
            reason_val=safe_reason,
            extra={"error": redact(str(exc))[:300]},
        )
        print(
            f"error: failed to clear emergency stop ({redact(str(exc))}); STOP remains active",
            file=sys.stderr,
        )
        return 1

    stopped_after = settings.stop_file.exists()
    if stopped_after:
        record(
            "emergency.resume_failed",
            outcome="failed",
            prev_stop=True,
            resulting_stop=True,
            confirm_val=True,
            reason_val=safe_reason,
            extra={"error": "STOP file still present after unlink"},
        )
        print(
            "error: STOP file still present after unlink; STOP remains active",
            file=sys.stderr,
        )
        return 1

    record(
        "emergency.resume",
        outcome="resumed",
        prev_stop=True,
        resulting_stop=False,
        confirm_val=True,
        reason_val=safe_reason,
    )
    print("STOP cleared")
    return 0


async def _ops(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.orchestrator.queue import JobQueue
    from nexus.orchestrator.worker import run_worker

    if args.command == "stop":
        settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).isoformat()
        settings.stop_file.write_text(f"stopped {stamp}\n", encoding="utf-8")
        cancelled = JobQueue(db).cancel_queued() if args.cancel else 0
        with db.session() as s:
            audit.append(s, "cli", "emergency.stop", None, {"cancelled": cancelled})
        print(f"STOP active ({settings.stop_file}); {cancelled} queued jobs cancelled")
        return 0
    if args.command == "resume":
        return _cli_resume(settings, db, args)
    if args.command == "jobs" and args.cancel is not None:
        state = JobQueue(db).request_cancel(args.cancel)
        with db.session() as s:
            audit.append(s, "cli", "job.cancel_requested", None,
                         {"job_id": args.cancel, "state": state})
        print({"cancelled": f"job {args.cancel} cancelled",
               "requested": f"job {args.cancel} will stop after its current step"}.get(
            state, f"job {args.cancel} not cancellable ({state})"))
        return 0 if state in ("cancelled", "requested") else 1
    if args.command == "jobs":
        from nexus.db.models import Job

        with db.session() as s:
            rows = list(s.scalars(select(Job).order_by(Job.id.desc()).limit(args.limit)))
            for j in rows:
                print(f"#{j.id:<5} {j.status:<10} {j.kind:<15} {(j.target or '-')[:45]:<45} "
                      f"try {j.attempts}/{j.max_attempts} {(j.error or '')[:60]}")
        print(json.dumps(JobQueue(db).counts()))
        return 0
    if args.command == "backup":
        from nexus.db.backup import backup_database, verify_restore

        if args.verify_restore:
            print(json.dumps(verify_restore(settings, db)))
            return 0
        result = backup_database(settings, db, keep=args.keep)
        print(json.dumps(result.to_dict()))
        return 0
    if args.command == "cycle":
        from nexus.orchestrator.cycle import run_cycle

        trigger = "scheduled" if getattr(args, "scheduled", False) else "manual"
        if trigger == "scheduled" and settings.project_root.resolve() == PROJECT_ROOT.resolve():
            from nexus.ops.services import ensure_services

            try:  # an API or dashboard that stopped is started again before the work
                await asyncio.to_thread(ensure_services, settings, db)
            except Exception as exc:  # noqa: BLE001 - never blocks the cycle
                print(f"service check failed: {exc.__class__.__name__}", file=sys.stderr)
        code = await run_cycle(settings, db, trigger=trigger,
                               max_jobs=getattr(args, "max_jobs", None))
        print(json.dumps({"cycle_exit": code}))
        return code
    stats = await run_worker(settings, db, max_jobs=getattr(args, "max_jobs", None))
    print(json.dumps(stats))
    return 0 if not stats.get("failed") else 1


def _notify_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.db.models import Notification
    from nexus.notify.service import (
        Category,
        Event,
        acknowledge,
        channel_minimums,
        deliver_pending,
        notify,
        severity_of,
        to_dict,
    )
    from nexus.orchestrator.cycle import assess_recovery, check_cycle_health, recover_missed_cycles

    if args.command == "health-check":
        allow_recover = bool(getattr(args, "recover", False))
        errors: list[str] = []
        if allow_recover:
            # The detached catch-up process (or the owner's own command): run it here.
            rec = asyncio.run(recover_missed_cycles(db, settings, allow_disabled=True))
            health = rec["health"]
            recovery = {k: v for k, v in rec.items() if k not in ("health",)}
        elif settings.cycle_auto_recover:
            # Scheduled check (sign-in, hourly, wake): start any catch-up in its own process,
            # so it is not cut off by this task's 10-minute limit.
            from nexus.orchestrator.launch import request_automatic_recovery

            health = check_cycle_health(db, settings, errors=errors)
            plan = assess_recovery(db, settings)
            started = request_automatic_recovery(db, settings, plan, actor="scheduler")
            action = "started" if started["started"] else (
                "waiting" if any(m["waiting"] for m in plan["missed_slots"]) else "none")
            recovery = {"action": action, "recovered_slot": None, "exit_code": None,
                        "pid": started.get("pid"), "plan": plan}
        else:
            health = check_cycle_health(db, settings, errors=errors)
            recovery = {"action": "disabled", "recovered_slot": None, "exit_code": None,
                        "plan": assess_recovery(db, settings)}
        daily: dict[str, Any] | None = None
        published: dict[str, Any] | None = None
        services: dict[str, Any] | None = None
        if not allow_recover:
            from nexus.ops import daily_contribution

            daily = daily_contribution.check_sync(db, settings)
            # public read-only status page (Cloudflare Pages)
            from nexus.ops import snapshot

            published = snapshot.publish(settings, db).to_dict()
            # restart the API or dashboard if either has stopped (owner saw a 502, 2026-12-12)
            # only from the primary code root (never let scratch runs touch live services)
            from nexus.ops import services as services_mod

            if settings.project_root.resolve() == PROJECT_ROOT.resolve():
                services = services_mod.ensure_services(settings, db)
            else:
                services = {"action": "skipped_scratch_root"}
        # Zero counts are only a clean bill of health when every check actually ran.
        print(json.dumps({"status": "check_failed" if errors else "ok", "health": health,
                          "errors": errors, "recovery": recovery, "contribution": daily,
                          "status_page": published, "services": services,
                          "delivery": deliver_pending(db, settings)}))
        return HEALTH_NOT_CHECKED if errors else 0
    if args.action == "telegram-chats":
        from nexus.notify.service import DeliveryError
        from nexus.notify.telegram_setup import find_chats

        try:
            chats = find_chats()
        except DeliveryError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not chats:
            print("No chats yet. Send any message to your bot in Telegram, then run this again.")
            return 0
        for chat in chats:
            print(f"{chat['id']:>16}  {chat['type']:<10} {chat['name']}")
        print("Put the id in .env as NEXUS_TELEGRAM_CHAT_ID=<id>.")
        return 0
    if args.action == "list":
        with db.session() as s:
            rows = list(s.scalars(select(Notification).order_by(Notification.id.desc()).limit(25)))
            for n in rows:
                d = to_dict(n)
                sent = ", ".join(f"{x['channel']}={x['status']}" for x in d["deliveries"]) or "-"
                state = "ack" if n.acknowledged_at else "NEW"
                print(f"#{n.id:<5} {state:<3} {n.severity:<8} x{n.occurrences:<3} "
                      f"{n.title[:60]:<60} [{sent}]")
        return 0
    if args.action == "ack":
        if not args.all and not args.id:
            print("give --id N (repeatable) or --all", file=sys.stderr)
            return 2
        print(f"acknowledged {acknowledge(db, None if args.all else args.id, 'cli')}")
        return 0
    if args.action == "deliver":
        print(json.dumps(deliver_pending(db, settings)))
        return 0
    if args.action == "setup":
        return _notify_setup(settings, db)
    from nexus.notify.channels import validate_channels

    problems = validate_channels(settings)
    if args.action == "check":
        enabled = ", ".join(sorted(["dashboard", *channel_minimums(settings)]))
        print(f"channels on: {enabled}")
        for problem in problems:
            print(f"problem: {problem}")
        print("configuration OK" if not problems else f"{len(problems)} problem(s)")
        return 1 if problems else 0
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    severity = severity_of(args.severity)
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    nid = notify(db, settings, Event(Category.TEST, severity, "NEXUS TEST notification",
                                     f"TEST only, no action needed. Sent from the CLI at {stamp}"
                                     " UTC to check delivery.",
                                     source="cli", dedupe_key=f"test:{stamp}"))
    with db.session() as s:
        row = s.get(Notification, nid) if nid else None
        print(json.dumps(to_dict(row) if row else {"error": "not recorded"}, indent=2))
    return 0 if nid else 1


def _notify_setup(settings: Settings, db: Database) -> int:
    """Interactive: secrets are typed hidden into Credential Manager, never echoed or logged."""
    import getpass
    from pathlib import Path

    from nexus.ai.keys import keyring_set
    from nexus.config import load_dotenv
    from nexus.db.models import Notification
    from nexus.notify.channels import secret
    from nexus.notify.service import Category, Event, Severity, notify, to_dict
    from nexus.notify.setup_wizard import Io, run_setup
    from nexus.notify.telegram_setup import find_chats

    if not sys.stdin.isatty():
        print("nexus notify setup is interactive: run it in your own terminal", file=sys.stderr)
        return 2
    root = Path(os.environ.get("NEXUS_ROOT", PROJECT_ROOT))

    def send_test(test_id: str) -> dict[str, Any]:
        fresh = Settings.load(root=root)  # picks up the values just saved to .env
        nid = notify(db, fresh, Event(
            Category.TEST, Severity.ERROR, f"NEXUS TEST notification {test_id}",
            f"This is a TEST from `nexus notify setup` (test id {test_id}). No action needed.",
            source="setup", dedupe_key=f"test:{test_id}"))
        with db.session() as s:
            row = s.get(Notification, nid) if nid else None
            return to_dict(row) if row else {"deliveries": []}

    def record_arrival(test_id: str, channel: str, arrived: bool) -> None:
        with db.session() as s:
            audit.append(s, "owner", "notify.test_arrival", channel,
                         {"test_id": test_id, "channel": channel, "arrived": arrived})

    io = Io(ask=input, ask_secret=getpass.getpass, say=print, store_secret=keyring_set,
            has_secret=lambda name: bool(secret(name)))
    return run_setup(root, io, current=load_dotenv(root / ".env"), find_chats=find_chats,
                     send_test=send_test, record_arrival=record_arrival)


async def _creator(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.creator.service import best_idea, generate_ideas
    from nexus.db.models import ProjectIdea

    if args.command == "ideas" and args.action == "generate":
        from nexus.ai.router import AIRouter

        ids = await generate_ideas(AIRouter(settings, db), db, args.count)
        print(f"{len(ids)} ideas stored")
    if args.command == "ideas":
        with db.session() as s:
            for row in s.scalars(select(ProjectIdea).order_by(ProjectIdea.score.desc())):
                print(f"#{row.id:<4} {row.score:>5.2f} {row.status:<9} {row.template:<16} "
                      f"{row.name:<28} {row.title[:50]}")
        return 0
    from nexus.orchestrator.worker import Services

    sv = Services(settings, db)
    try:
        idea = args.idea or best_idea(db, settings.min_idea_score)
        if idea is None:
            print("no proposed idea above the score threshold", file=sys.stderr)
            return 1
        from nexus.autonomy import approvals
        from nexus.core.policy import PolicyViolation
        from nexus.creator.service import (
            CreatorError,
            create_approved_project,
            request_creation,
        )
        from nexus.github.client import GitHubError, RateLimitExhausted

        try:
            approval_id = request_creation(db, settings, idea)
        except (approvals.ApprovalError, CreatorError) as exc:
            print(f"creator approval blocked: {exc}", file=sys.stderr)
            return 2
        row = approvals.get(db, approval_id) or {}
        if row.get("status") != "approved":
            print(f"approval #{approval_id} is {row.get('status')}: a new repository needs your "
                  f"approval first (`nexus approvals approve {approval_id} --reason ...`)")
            return 3
        try:
            out = await create_approved_project(
                settings,
                db,
                idea,
                approval_id=approval_id,
                writer=await sv.writer(),
                reader=await sv.reader(),
            )
        except RateLimitExhausted as exc:
            print(f"GitHub rate limit: {exc}", file=sys.stderr)
            return 4
        except (PolicyViolation, CreatorError, GitHubError) as exc:
            print(f"creator failed: {exc}", file=sys.stderr)
            return 2
        if out.get("status") == "uncertain":
            print(
                f"repository creation for approval #{approval_id} is uncertain "
                f"(operation {out.get('operation_id')}): reconcile before retrying",
                file=sys.stderr,
            )
            return 5
        if out.get("status") != "created":
            print(
                f"repository creation skipped ({out.get('reason', out.get('status'))})",
                file=sys.stderr,
            )
            return 3
        full = str(out["repository"])
        print(f"created private repository {full}")
        return 0
    finally:
        await sv.aclose()


def _autonomy_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.autonomy import approvals
    from nexus.autonomy.control import kill_switch
    from nexus.core.policy import MODES, AutonomyError, AutonomyPolicy

    policy = AutonomyPolicy(settings, db)

    def show(full_name: str) -> None:
        eff = policy.effective(full_name)
        print(f"{eff.full_name}: mode {eff.mode} ({eff.mode_name}, from {eff.source}); "
              f"writes {'authorised' if eff.write_authorized else 'not authorised'}")
        for op, d in eff.operations.items():
            print(f"  {op:<14} {d.permission:<9} {d.reasons[-1]}")
        print(f"  auto-repair categories: {', '.join(eff.repair_categories) or 'none'}; "
              f"max risk {eff.max_risk}; limits {eff.max_files} files / {eff.max_lines} lines / "
              f"{eff.max_prs_per_day} PR per day; rollback {eff.rollback}")

    def parse_ops(items: list[str] | None) -> dict[str, str] | None:
        if not items:
            return None
        out: dict[str, str] = {}
        for item in items:
            op, _, perm = item.partition("=")
            out[op.strip()] = perm.strip()
        return out

    try:
        if args.command == "approvals":
            if args.action in ("approve", "reject"):
                if args.id is None:
                    print("error: give the approval id", file=sys.stderr)
                    return 2
                if args.action == "approve" and settings.stop_file.exists():
                    print("error: the emergency stop is on, so an approved action could not run; "
                          "clear the stop first, then approve", file=sys.stderr)
                    return 2
                row = approvals.decide(db, args.id, args.action, "cli", args.reason)
                print(f"approval #{row['id']} {row['status']}: {row['title']}")
                if row["status"] == "approved":
                    from nexus.core.policy import PolicyViolation
                    from nexus.orchestrator.queue import JobQueue

                    try:
                        JobQueue(db, settings=settings).enqueue(
                            "approval", f"approval#{row['id']}", {"approval_id": row["id"]},
                            priority=5)
                        print("queued; it runs with the next `nexus worker` or daily cycle")
                    except PolicyViolation as exc:
                        print(f"approved, but not queued ({exc})", file=sys.stderr)
                        return 2
                return 0
            if args.action == "show":
                row = approvals.get(db, args.id or 0)
                if row is None:
                    print("no such approval", file=sys.stderr)
                    return 1
                print(json.dumps(row, indent=2, default=str))
                return 0
            for row in approvals.list_approvals(db, None if args.all else "pending"):
                print(f"#{row['id']:<4} {row['status']:<9} {row['kind']:<11} "
                      f"{row['risk_tier'] or '-':<8} {row['repository']:<40} {row['title'][:60]}")
            return 0
        if args.action == "show":
            g = policy.global_settings()
            print(f"global limit: mode {g['mode']} ({g['mode_name']}); default for repositories: "
                  f"mode {g['default_mode']} ({g['default_mode_name']}); overrides: "
                  f"{g['operations'] or 'none'}; emergency stop: {'ON' if g['stop'] else 'off'}")
            if args.repo:
                show(_full(settings, args.repo))
            else:
                for eff in policy.effective_all():
                    ops = " ".join(f"{op}={d.permission}" for op, d in eff.operations.items()
                                   if op != "scan")
                    print(f"  {eff.mode} {eff.mode_name:<10} {eff.source:<10} "
                          f"{eff.full_name:<45} {ops}")
            return 0
        if args.action == "modes":
            from nexus.core.policy.autonomy import MODE_DEFAULTS, MODE_SUMMARY

            for mode, name in MODES.items():
                print(f"{mode} {name:<10} {MODE_SUMMARY[mode]}")
                print("    " + " ".join(f"{op}={perm}" for op, perm in MODE_DEFAULTS[mode].items()))
            return 0
        if args.action == "set-global":
            g = policy.set_global("cli", args.reason, mode=args.mode,
                                  default_mode=args.default_mode,
                                  operations=parse_ops(args.op))
            print(f"global limit mode {g['mode']} ({g['mode_name']}), default mode "
                  f"{g['default_mode']}, overrides {g['operations'] or 'none'}")
            return 0
        if args.action == "set":
            if not args.repo:
                print("error: give a repository", file=sys.stderr)
                return 2
            fields: dict[str, object] = {}
            if args.mode is not None:
                fields["mode"] = None if args.mode == 0 else args.mode
            if args.op:
                current = policy.effective(_full(settings, args.repo)).stored or {}
                ops = dict(current.get("operations") or {})
                ops.update(parse_ops(args.op) or {})
                fields["operations"] = ops
            if args.categories is not None:
                fields["repair_categories"] = [c for c in args.categories.split(",") if c]
            for name in ("max_risk", "max_files", "max_lines", "max_prs_per_day", "rollback"):
                value = getattr(args, name)
                if value is not None:
                    fields[name] = value
            policy.set_repository(_full(settings, args.repo), "cli", args.reason, fields=fields)
            show(_full(settings, args.repo))
            return 0
        if args.action == "reset":
            done = policy.reset_repository(_full(settings, args.repo or ""), "cli", args.reason)
            print("policy removed; the repository inherits the defaults" if done
                  else "no policy stored for that repository")
            return 0
        if args.action == "kill":
            result = kill_switch(settings, db, "cli", args.reason)
            print(f"KILL SWITCH: emergency stop on, global limit mode 1 (observe) (was "
                  f"{result['mode_before']}); {result['cancelled']} queued jobs cancelled, "
                  f"{len(result['cancel_requested'])} running jobs asked to stop")
            return 0
    except (AutonomyError, approvals.ApprovalError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1


def _fleet_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.core.policy import is_scan_allowed
    from nexus.intelligence.fleet import fleet_status

    report = fleet_status(db, fresh_days=args.days)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for r in report["repositories"]:
            c = r["coverage"]
            cov = f"{round(c * 100)}%" if isinstance(c, int | float) else "-"
            print(f"{r['repository'].split('/')[-1]:<40} {r['state']:<9} {cov:>5}  {r['reason']}")
        counts = ", ".join(f"{k} {v}" for k, v in report["counts"].items() if v)
        print(f"{report['total']} repositories: {counts}")
        print(f"to refresh: {len(report['refresh'])}")
    if not args.refresh:
        return 0
    if settings.stop_file.exists():
        print(f"error: emergency stop is active ({settings.stop_file}); "
              "no scan jobs queued", file=sys.stderr)
        return 2
    from nexus.orchestrator.queue import JobQueue

    queue = JobQueue(db, settings=settings)
    allowed = [name for name in report["refresh"] if is_scan_allowed(settings, name)]
    skipped_scope = len(report["refresh"]) - len(allowed)
    queued = [name for name in allowed if queue.enqueue("scan", name, priority=80) is not None]
    with db.session() as s:
        audit.append(s, "cli", "fleet.refresh_queued", None, {
            "queued": len(queued), "skipped_out_of_scope": skipped_scope,
            "already_active": len(allowed) - len(queued),
        })
    print(f"queued {len(queued)} scan job(s); already queued or running: "
          f"{len(allowed) - len(queued)}; outside scan scope: {skipped_scope}. "
          "Run them with `nexus worker`.")
    return 0


def _memory_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.memory import service as mem
    from nexus.memory.embeddings import embedder_for

    emb = embedder_for(settings)
    repo = _full(settings, args.repo) if args.repo else None
    try:
        if args.action == "search":
            if not args.target:
                print("error: give a query", file=sys.stderr)
                return 2
            for r in mem.recall(db, args.target, repository=repo, embedder=emb,
                                kinds=[args.kind] if args.kind else None, limit=args.limit):
                print(f"#{r.id:<5} {r.score:.3f} {r.reasons['method']:<8} {r.line()[:180]}")
            return 0
        if args.action == "show":
            row = mem.get_entry(db, int(args.target or 0))
            if row is None:
                print("no such memory", file=sys.stderr)
                return 2
            print(json.dumps(row, indent=2))
            return 0
        if args.action == "add":
            if not args.text or not args.kind:
                print("error: give --kind and --text", file=sys.stderr)
                return 2
            entry_id, created = mem.remember(
                db, kind=args.kind, title=args.title or args.text[:80], content=args.text,
                source="user:cli", repository=repo, approved=True, embedder=emb, actor="cli")
            print(f"memory #{entry_id} {'stored' if created else 'already known'}")
            return 0
        if args.action == "correct":
            new_id = mem.correct(db, int(args.target or 0), args.text, reason=args.reason,
                                 actor="cli", embedder=emb)
            print(f"memory #{args.target} corrected by #{new_id}")
            return 0
        if args.action == "forget":
            if args.target:
                print("forgotten" if mem.forget(db, int(args.target), reason=args.reason,
                                                actor="cli") else "no such memory")
            elif repo:
                print(f"{mem.forget_repository(db, repo, reason=args.reason, actor='cli')} "
                      f"entries forgotten for {repo}")
            else:
                print("error: give a memory id or --repo", file=sys.stderr)
                return 2
            return 0
        if args.action == "stats":
            print(json.dumps(mem.stats(db), indent=2))
            return 0
        if args.action == "reindex":
            if emb is None:
                print("embeddings are off (NEXUS_MEMORY_EMBEDDINGS=off)", file=sys.stderr)
                return 2
            print(f"{mem.reindex(db, emb)} entries embedded with {emb.model}")
            return 0
        for row in mem.list_entries(db, repository=repo, kind=args.kind,  # list
                                    include_superseded=args.all, limit=args.limit):
            flag = f" (replaced by #{row['superseded_by']})" if row["superseded_by"] else ""
            print(f"#{row['id']:<5} {row['kind']:<12} {(row['repository'] or 'global'):<40} "
                  f"{row['title'][:60]}{flag}")
        return 0
    except KeyError:
        print("no such memory", file=sys.stderr)
        return 2
    except mem.MemoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


async def _agents_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.agents import workflows
    from nexus.agents.roles import AGENTS, ROLE_TITLES
    from nexus.agents.store import AgentStore
    from nexus.db.models import AgentGoal
    from nexus.orchestrator.worker import Services

    if args.action == "roles":
        for role, agent in AGENTS.items():
            print(f"{ROLE_TITLES[role]:<22} {agent.description}")
        return 0
    if args.action in ("review", "repair"):
        if not args.target:
            print("error: give a repository", file=sys.stderr)
            return 2
        from nexus.core.policy import PolicyViolation

        kind = "repo_review" if args.action == "review" else "repair"
        params = {"rescan": True} if args.rescan else {}
        if args.finding is not None:
            params["finding_id"] = args.finding
        try:
            goal_id, created = workflows.start_goal(settings, db, kind,
                                                    _full(settings, args.target),
                                                    requested_by="cli", params=params)
        except PolicyViolation as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"goal {goal_id} {'created' if created else 'already active'} ({kind})")
        if not args.run:
            print("run it with `nexus agents run` (or the next daily cycle)")
            return 0
    if args.action in ("run", "review", "repair"):
        services = Services(settings, db)
        try:
            runtime = workflows.build_runtime(
                settings, db, services,
                concurrency=args.concurrency or settings.agent_concurrency)
            stats = await runtime.run(until_idle=True)
        finally:
            await services.aclose()
        print(json.dumps(stats))
        return 0 if not stats.get("failed") else 1
    if args.action == "cancel":
        if not args.target or len(args.reason.strip()) < 5:
            print("error: give a goal id and --reason (5+ characters)", file=sys.stderr)
            return 2
        print(AgentStore(db).cancel_goal(int(args.target), "cli", args.reason))
        return 0
    if args.action == "show":
        if not args.target:
            print("error: give a goal id", file=sys.stderr)
            return 2
        with db.session() as s:
            goal = s.get(AgentGoal, int(args.target))
            if goal is None:
                print("no such goal", file=sys.stderr)
                return 2
            print(f"goal {goal.id} {goal.kind} {goal.target}: {goal.status} "
                  f"(AI calls {goal.ai_calls_used}/{goal.ai_calls_budget})")
            print(json.dumps(goal.summary, indent=2, default=str))
        for t in workflows.task_rows(db, int(args.target)):
            print(f"  #{t['id']:<5} {t['role']:<14} {t['step']:<18} {t['status']:<10} "
                  f"after {t['depends_on']} {('- ' + t['error'][:100]) if t['error'] else ''}")
        return 0
    with db.session() as s:  # status
        goals = list(s.scalars(select(AgentGoal).order_by(AgentGoal.id.desc()).limit(15)))
        for g in goals:
            print(f"#{g.id:<5} {g.kind:<12} {g.status:<10} {g.target or '-':<45} "
                  f"{g.summary.get('result', '') if g.summary else ''}")
    if not goals:
        print("no agent goals yet")
    return 0


def _full(settings: Settings, repo: str) -> str:
    return repo if "/" in repo else f"{settings.github_owner}/{repo}"


def _audit_verify(db: Database) -> int:
    with db.session() as s:
        result = audit.verify(s)
    if result.ok:
        print(f"audit chain OK ({result.entries} entries)")
        return 0
    print(f"audit chain BROKEN at entry {result.first_bad_id}: {result.reason}", file=sys.stderr)
    return 3


def safe_output(*streams: object) -> None:
    """Never crash on a character the console cannot show (e.g. `❯` in tool output on a
    cp1252 Windows pipe): piped output becomes UTF-8, a console replaces what it cannot show."""
    for stream in streams or (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        isatty = getattr(stream, "isatty", lambda: False)
        reconfigure(errors="replace") if isatty() else reconfigure(encoding="utf-8",
                                                                     errors="replace")


def _update_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.api.app import default_client_factory
    from nexus.updater import UpdateError, Updater

    updater = Updater(settings, db, client_factory=default_client_factory)
    try:
        if args.action == "run":  # started by `install`; not meant to be typed
            if args.id is None:
                print("error: give the update's number", file=sys.stderr)
                return 2
            return 0 if updater.prepare(args.id) == "switching" else 1
        if args.action in ("check", "install"):
            asyncio.run(updater.check())
        view = updater.overview()
        seen = view["check"]
        if args.action == "install":
            if seen is None or seen["state"] != "ready":
                print(f"nothing to install: {seen['reason'] if seen else 'not checked'}")
                return 1
            if not args.confirm:
                print(f"{seen['latest']['sha'][:9]} {seen['latest']['title']} is ready. "
                      "Add --confirm to test and install it.")
                return 2
            print(f"update #{updater.start(seen['latest']['sha'], requested_by='cli')} started; "
                  "follow it with `nexus update`")
            return 0
    except UpdateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(view, indent=2))
        return 0
    here = view["installed"]
    print(f"installed: {here['sha'][:9]} {here['title']}" if here["sha"]
          else f"installed: unknown ({here['error']})")
    print(f"newest:    {seen['state']}: {seen['reason']}" if seen
          else "newest:    not checked yet (nexus update check)")
    for reason in view["blockers"]:
        print(f"  cannot install now: {reason}")
    for u in view["updates"]:
        print(f"update #{u['id']} to {u['to_sha'][:9]}: {u['status']}"
              + (f" ({u['error']})" if u["error"] else ""))
    return 0


def _problems_cmd(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from nexus.maintenance import Maintenance, MaintenanceError

    own = Maintenance(settings, db)
    try:
        if args.action != "list":
            if args.id is None:
                print("error: give the problem's number", file=sys.stderr)
                return 2
            if args.action == "repair":
                print(json.dumps(own.prepare_fix(args.id, requested_by="cli")))
            else:
                own.dismiss(args.id, args.reason, by="cli")
                print(f"problem #{args.id} dismissed until it happens again")
            return 0
    except MaintenanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    own.collect()
    problems = own.overview()["problems"]
    if args.json:
        print(json.dumps(problems, indent=2))
        return 0
    for p in problems:
        print(f"#{p['id']} [{p['state']}] {p['exception']} in {p['function']} "
              f"({p['path']}:{p['line']}) x{p['occurrences']}")
    if not problems:
        print("no problems recorded")
    return 0


def main(argv: list[str] | None = None) -> int:
    safe_output()
    parser = argparse.ArgumentParser(prog="nexus", description="NEXUS AI control CLI")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show GitHub auth + rate limit")
    d = sub.add_parser("discover", help="discover repositories (read-only)")
    d.add_argument("--no-enrich", action="store_true", help="list only, skip per-repo calls")
    d.add_argument("--max-enrich", type=int, default=None, help="enrich at most N repositories")
    i = sub.add_parser("inventory", help="print the stored inventory")
    i.add_argument("--json", action="store_true")
    sub.add_parser("audit-verify", help="verify the audit hash chain")
    al = sub.add_parser("audit-log", help="read the audit history, newest first (read-only)")
    al.add_argument("--limit", type=int, default=30)
    al.add_argument("--action", help="action prefix, e.g. approval. or autonomy.")
    al.add_argument("--target", help="target contains, e.g. a repository name")
    al.add_argument("--actor", help="actor contains")
    al.add_argument("--json", action="store_true")
    sc = sub.add_parser("scan", help="clone + sandboxed scan of one repository (read-only)")
    sc.add_argument("repo", nargs="?", help="owner/name or name")
    sc.add_argument("--deep", action="store_true", help="also run builds")
    sc.add_argument("--reassess", action="store_true",
                    help="apply the coverage cap to older partial scans (no rescan)")
    keys = sub.add_parser("keys", help="manage API and GitHub keys in Windows Credential Manager")
    keys.add_argument("action", choices=["list", "set", "delete"])
    keys.add_argument("name", nargs="?", help="e.g. GEMINI_API_KEY_01 or NEXUS_GITHUB_READ_TOKEN")
    ai = sub.add_parser("ai", help="AI provider status / ask / benchmark")
    ai.add_argument("action", choices=["status", "ask", "benchmark"])
    ai.add_argument("prompt", nargs="?")
    ai.add_argument("--complexity", choices=["low", "medium", "high"], default="medium")
    ai.add_argument("--public", action="store_true", help="allow cloud providers")
    fi = sub.add_parser("findings", help="open findings from the latest scan")
    fi.add_argument("repo")
    fi.add_argument("--all", action="store_true", help="include smells and info")
    fi.add_argument("--triage", type=int, metavar="ID",
                    help="finding id to mark (see --as and --reason)")
    fi.add_argument("--as", dest="triage_as", default="false_positive",
                    choices=["false_positive", "accepted_risk", "open"])
    fi.add_argument("--reason", default="", help="why (kept in the audit log)")
    rp = sub.add_parser("repair", help="fix one confirmed/probable finding (policy-gated)")
    rp.add_argument("repo")
    rp.add_argument("--finding", type=int, default=None, help="finding id (default: top one)")
    rp.add_argument("--dry-run", action="store_true", help="verify locally, never write")
    sub.add_parser("merge-pending", help="re-evaluate the merge gate for open NEXUS PRs")
    fx = sub.add_parser("fixture", help="private sandbox fixture: create | seed | e2e")
    fx.add_argument("action", choices=["create", "seed", "e2e"])
    cy = sub.add_parser("cycle", help="plan the daily cycle and run the worker until idle")
    cy.add_argument("--scheduled", action="store_true", help="started by the Windows task")
    nt = sub.add_parser("notify", help="notifications: list | ack | test | check | deliver | "
                                       "telegram-chats")
    nt.add_argument("action", choices=["list", "ack", "test", "check", "deliver",
                                       "telegram-chats", "setup"])
    nt.add_argument("--id", type=int, action="append", help="notification id(s) for ack")
    nt.add_argument("--all", action="store_true", help="ack: every unacknowledged alert")
    nt.add_argument("--severity", default="WARNING", help="test: INFO..CRITICAL")
    hc = sub.add_parser("health-check", help="detect missed/interrupted cycles and stalled jobs, "
                                             "then deliver pending alerts (exit 0 checked, "
                                             f"{HEALTH_NOT_CHECKED} could not check)")
    hc.add_argument("--recover", action="store_true",
                    help="run missed-cycle catch-up if eligible inside the catch-up window")
    wk = sub.add_parser("worker", help="run queued jobs until the queue is empty")
    wk.add_argument("--max-jobs", type=int, default=None)
    jb = sub.add_parser("jobs", help="list recent jobs")
    jb.add_argument("--limit", type=int, default=30)
    jb.add_argument("--cancel", type=int, metavar="ID",
                    help="cancel a queued job, or stop a running scan between steps")
    st = sub.add_parser("stop", help="emergency stop: no new side effects")
    st.add_argument("--cancel", action="store_true", help="also cancel queued jobs")
    rs = sub.add_parser(
        "resume",
        help="clear the emergency stop (requires --reason and --confirm)",
    )
    rs.add_argument(
        "--reason",
        default=None,
        help="why NEXUS is being resumed (required, 1-500 chars; redacted and audited)",
    )
    rs.add_argument(
        "--confirm",
        action="store_true",
        help="explicitly confirm clearing the emergency STOP",
    )
    bk = sub.add_parser("backup", help="consistent, rotated backup of the database")
    bk.add_argument("--keep", type=int, default=None, help="backups to keep (default 14)")
    bk.add_argument("--verify-restore", action="store_true",
                    help="restore drill: check the newest backup in a scratch copy")
    idp = sub.add_parser("ideas", help="project ideas: list | generate")
    idp.add_argument("action", choices=["list", "generate"], nargs="?", default="list")
    idp.add_argument("--count", type=int, default=5)
    cr = sub.add_parser("create", help="create a private starter repo from the best idea")
    cr.add_argument("idea", type=int, nargs="?", default=None)
    au = sub.add_parser("autonomy", help="autonomy modes and repository policies: show | modes | "
                                         "set-global | set | reset | kill")
    au.add_argument("action", choices=["show", "modes", "set-global", "set", "reset", "kill"])
    au.add_argument("repo", nargs="?", default=None)
    au.add_argument("--mode", type=int, choices=[0, 1, 2, 3, 4, 5], default=None,
                    help="1 observe .. 5 full (set: 0 = inherit the default)")
    au.add_argument("--default-mode", type=int, choices=[1, 2, 3, 4, 5], default=None,
                    help="set-global: mode for repositories without a policy")
    au.add_argument("--op", action="append", metavar="OP=PERM",
                    help="operation override: deny | approval | inherit (repeatable)")
    au.add_argument("--categories", default=None,
                    help="set: finding categories repaired automatically (comma separated)")
    au.add_argument("--max-risk", choices=["low", "medium"], default=None)
    au.add_argument("--max-files", type=int, default=None)
    au.add_argument("--max-lines", type=int, default=None)
    au.add_argument("--max-prs-per-day", type=int, default=None)
    au.add_argument("--rollback", choices=["delete_branch", "keep_branch"], default=None)
    au.add_argument("--reason", default="", help="why (required for changes; audited)")
    ap = sub.add_parser("approvals", help="actions waiting for your approval: list | show | "
                                          "approve | reject")
    ap.add_argument("action", choices=["list", "show", "approve", "reject"], nargs="?",
                    default="list")
    ap.add_argument("id", type=int, nargs="?", default=None)
    ap.add_argument("--all", action="store_true", help="list: include decided approvals")
    ap.add_argument("--reason", default="", help="why (required; audited)")
    ag = sub.add_parser("agents", help="multi-agent goals: roles | review | repair | run | "
                                       "status | show | cancel")
    ag.add_argument("action", choices=["roles", "review", "repair", "run", "status", "show",
                                       "cancel"], nargs="?", default="status")
    ag.add_argument("target", nargs="?", default=None,
                    help="repository (review/repair) or goal id (show/cancel)")
    ag.add_argument("--finding", type=int, default=None, help="repair: this finding id")
    ag.add_argument("--rescan", action="store_true", help="review: scan even if a fresh "
                                                          "scan exists")
    ag.add_argument("--run", action="store_true", help="review/repair: run the agents now")
    ag.add_argument("--concurrency", type=int, default=None)
    ag.add_argument("--reason", default="", help="cancel: why (audited)")
    fl = sub.add_parser("fleet", help="scan state of every repository (fresh, partial, empty, "
                                      "failed, legacy, outdated, running, never)")
    fl.add_argument("--days", type=int, default=7, help="a complete scan is fresh this long")
    fl.add_argument("--json", action="store_true")
    fl.add_argument("--refresh", action="store_true",
                    help="queue a scan for every repository that is not fresh (read-only)")
    me = sub.add_parser("memory", help="long-term memory: list | search | show | add | "
                                       "correct | forget | stats | reindex")
    me.add_argument("action", choices=["list", "search", "show", "add", "correct", "forget",
                                       "stats", "reindex"], nargs="?", default="list")
    me.add_argument("target", nargs="?", default=None, help="query (search) or memory id")
    me.add_argument("--repo", default=None, help="limit to one repository")
    me.add_argument("--kind", default=None, help="architecture | bug | fix | failed_fix | "
                                                  "decision | instruction | execution | policy")
    me.add_argument("--title", default=None)
    me.add_argument("--text", default="", help="add/correct: the text")
    me.add_argument("--reason", default="", help="correct/forget: why (audited)")
    me.add_argument("--limit", type=int, default=20)
    me.add_argument("--all", action="store_true", help="list: include replaced entries")
    sn = sub.add_parser("snapshot", help="public read-only status page: export it to "
                                         "data/status-site, or publish it to Cloudflare Pages")
    sn.add_argument("action", choices=["export", "publish"])
    sn.add_argument("--detail", choices=["summary", "full"], default=None,
                    help="export only: override NEXUS_SNAPSHOT_DETAIL")
    dcm = sub.add_parser("contribution", help="daily contribution check: ask GitHub now, or "
                                              "show the record per day (read-only)")
    dcm.add_argument("action", nargs="?", choices=["check", "history"], default="check")
    dr = sub.add_parser("doctor", help="read-only health report of the whole platform")
    dr.add_argument("--json", action="store_true")
    dr.add_argument("--no-probe", action="store_true",
                    help="database and files only: do not contact Docker, Ollama or Windows")
    ca = sub.add_parser("cache", help="shared dependency cache: status | prune | clear")
    ca.add_argument("action", choices=["status", "prune", "clear"], nargs="?",
                    default="status")
    srv = sub.add_parser("serve", help="run the local API")
    srv.add_argument("--port", type=int, default=None)
    srv.add_argument("--no-background", action="store_true",
                     help="answer requests only: no health loop, no alerts, no catch-up")
    up = sub.add_parser("update", help="newer NEXUS version: status | check | install (tested in "
                                       "a separate copy, rolled back on failure)")
    up.add_argument("action", choices=["status", "check", "install", "run"], nargs="?",
                    default="status")
    up.add_argument("id", type=int, nargs="?", default=None, help=argparse.SUPPRESS)
    up.add_argument("--confirm", action="store_true", help="install: start it now")
    up.add_argument("--json", action="store_true")
    pb = sub.add_parser("problems", help="crashes NEXUS recorded in itself: list | repair ID | "
                                         "dismiss ID --reason")
    pb.add_argument("action", choices=["list", "repair", "dismiss"], nargs="?", default="list")
    pb.add_argument("id", type=int, nargs="?", default=None)
    pb.add_argument("--reason", default="")
    pb.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    settings = Settings.load()
    configure_logging(settings.log_dir)
    db = Database(settings.database_url)
    if args.command == "health-check":
        # Runs at sign-in, possibly before the disk or another process has let go of the
        # database: retry briefly, then say "not ready" instead of failing with a traceback.
        from nexus.orchestrator.cycle import wait_for_database

        problem = wait_for_database(db)
        if problem is not None:
            print(json.dumps({"status": "not_ready", "component": "database",
                              "detail": problem, "retryable": True}))
            db.dispose()
            return HEALTH_NOT_CHECKED
    else:
        db.create_all()
    try:
        if args.command == "status":
            return asyncio.run(_status(settings))
        if args.command == "discover":
            return asyncio.run(_discover(settings, db, not args.no_enrich, args.max_enrich))
        if args.command == "inventory":
            return _inventory(db, args.json)
        if args.command == "audit-verify":
            return _audit_verify(db)
        if args.command == "audit-log":
            from nexus.ops.audit_view import audit_history, render

            rows = audit_history(db, limit=args.limit, action=args.action, target=args.target,
                                 actor=args.actor)
            print(json.dumps(rows, indent=2, default=str) if args.json else render(rows))
            return 0
        if args.command == "scan":
            from nexus.core.policy import PolicyViolation
            from nexus.intelligence.scan_service import reassess_partial_scans, scan_repository

            if args.reassess:
                print(json.dumps(reassess_partial_scans(db), indent=2))
                return 0
            if not args.repo:
                print("error: give a repository, or --reassess", file=sys.stderr)
                return 2
            try:
                report = scan_repository(settings, db, _full(settings, args.repo), deep=args.deep)
            except PolicyViolation as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(report.to_dict(), indent=2, default=str))
            return 0 if report.status == "succeeded" else 1
        if args.command == "keys":
            return _keys(settings, args.action, args.name)
        if args.command == "ai":
            return asyncio.run(_ai(settings, db, args))
        if args.command == "findings" and args.triage is not None:
            from nexus.intelligence.triage import TriageError, triage_finding

            try:
                done = triage_finding(db, args.triage, args.triage_as, args.reason, actor="cli")
            except TriageError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(f"finding {done['id']}: {done['from']} -> {done['status']} "
                  f"({done['rows']} row(s)); repository health now {done['health']}")
            return 0
        if args.command == "findings":
            from nexus.intelligence.scan_service import open_findings

            rows = open_findings(db, _full(settings, args.repo),
                                 "info" if args.all else "probable")
            for f in rows:
                loc = f"{f.path}:{f.line}" if f.line else (f.path or "-")
                print(f"[{f.confidence:<9} {f.severity:<8}] {f.tool:<10} {f.rule:<24} {loc}")
                print(f"    #{f.id} {f.message[:150]}")
                if f.evidence:
                    print(f"    evidence: {f.evidence[:150]}")
            print(f"{len(rows)} findings")
            return 0
        if args.command in ("notify", "health-check"):
            return _notify_cmd(settings, db, args)
        if args.command in ("cycle", "worker", "jobs", "stop", "resume", "backup"):
            return asyncio.run(_ops(settings, db, args))
        if args.command in ("autonomy", "approvals"):
            return _autonomy_cmd(settings, db, args)
        if args.command == "agents":
            return asyncio.run(_agents_cmd(settings, db, args))
        if args.command == "memory":
            return _memory_cmd(settings, db, args)
        if args.command == "fleet":
            return _fleet_cmd(settings, db, args)
        if args.command == "snapshot":
            from nexus.ops import snapshot

            if args.action == "export":
                out = snapshot.export_site(settings, db, detail=args.detail)
                print(json.dumps({"exported": str(out)}))
                return 0
            res = snapshot.publish(settings, db, force=True)
            print(json.dumps(res.to_dict()))
            return 0 if res.action == "published" else 1
        if args.command == "contribution":
            from nexus.ops import daily_contribution

            if args.action == "history":
                print(json.dumps(daily_contribution.history(db), indent=2))
                return 0
            result = daily_contribution.check_sync(db, settings, force=True)
            print(json.dumps(result, default=str))
            return 1 if result["state"] in ("error", "waiting") else 0
        if args.command == "update":
            return _update_cmd(settings, db, args)
        if args.command == "problems":
            return _problems_cmd(settings, db, args)
        if args.command == "doctor":
            from nexus.ops.diagnostics import collect, render

            report = collect(settings, db, probe=not args.no_probe)
            print(json.dumps(report, indent=2, default=str) if args.json else render(report))
            return 1 if report["status"] == "fail" else 0
        if args.command == "cache":
            from nexus.execution.depcache import DependencyCache

            cache = DependencyCache(settings, db)
            if args.action == "clear":
                print(json.dumps({"removed_volumes": cache.clear()}))
            elif args.action == "prune":
                print(json.dumps(cache.enforce_limit(), indent=2))
            else:
                print(json.dumps(cache.stats(), indent=2))
            return 0
        if args.command in ("ideas", "create"):
            return asyncio.run(_creator(settings, db, args))
        if args.command in ("repair", "merge-pending", "fixture"):
            return asyncio.run(_repair_cmd(settings, db, args))
        if args.command == "serve":
            import uvicorn

            from nexus.api.app import create_app

            app = (create_app(settings, db, health_interval_s=0) if args.no_background
                   else create_app(settings, db))
            uvicorn.run(app, host=settings.api_host,
                        port=args.port or settings.api_port)
            return 0
    except CredentialError as exc:
        print(f"credential error: {exc}", file=sys.stderr)
        return 4
    finally:
        db.dispose()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
