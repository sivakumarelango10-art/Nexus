"""`nexus` command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime

from sqlalchemy import select

from nexus import __version__, audit
from nexus.config import Settings
from nexus.db.models import Repository
from nexus.db.session import Database
from nexus.github.auth import CredentialError, resolve_credential
from nexus.github.client import GitHubClient
from nexus.inventory.service import run_discovery
from nexus.logging_setup import configure_logging

log = logging.getLogger("nexus")


def _client(settings: Settings) -> GitHubClient:
    credential = resolve_credential(settings.github_auth_mode, os.environ)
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
    return 0 if result.status in ("succeeded", "partial") else 1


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

    from nexus.ai.keys import SLOTS, keyring_delete, keyring_set, load_slots

    valid = {f"{p.upper()}_API_KEY_{i:02d}" for p, n in SLOTS.items() for i in range(1, n + 1)}
    if action == "list":
        configured = {s.env_name: s for s in load_slots(settings.env)}
        for slot_name in sorted(valid):
            slot = configured.get(slot_name)
            state = f"set ({slot.source}, group={slot.quota_group})" if slot else "-"
            print(f"{slot_name:<20} {state}")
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
        resp = await router.generate(AIRequest(
            "cli_ask", args.prompt, complexity=args.complexity,
            privacy="public" if args.public else "private"))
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


def main(argv: list[str] | None = None) -> int:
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
    sc = sub.add_parser("scan", help="clone + sandboxed scan of one repository (read-only)")
    sc.add_argument("repo", help="owner/name or name")
    sc.add_argument("--deep", action="store_true", help="also run builds")
    keys = sub.add_parser("keys", help="manage API keys in Windows Credential Manager")
    keys.add_argument("action", choices=["list", "set", "delete"])
    keys.add_argument("name", nargs="?", help="e.g. GEMINI_API_KEY_01")
    ai = sub.add_parser("ai", help="AI provider status / ask / benchmark")
    ai.add_argument("action", choices=["status", "ask", "benchmark"])
    ai.add_argument("prompt", nargs="?")
    ai.add_argument("--complexity", choices=["low", "medium", "high"], default="medium")
    ai.add_argument("--public", action="store_true", help="allow cloud providers")
    fi = sub.add_parser("findings", help="open findings from the latest scan")
    fi.add_argument("repo")
    fi.add_argument("--all", action="store_true", help="include smells and info")
    srv = sub.add_parser("serve", help="run the local API")
    srv.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)

    settings = Settings.load()
    configure_logging(settings.log_dir)
    db = Database(settings.database_url)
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
        if args.command == "scan":
            from nexus.intelligence.scan_service import scan_repository

            report = scan_repository(settings, db, _full(settings, args.repo), deep=args.deep)
            print(json.dumps(report.to_dict(), indent=2, default=str))
            return 0 if report.status == "succeeded" else 1
        if args.command == "keys":
            return _keys(settings, args.action, args.name)
        if args.command == "ai":
            return asyncio.run(_ai(settings, db, args))
        if args.command == "findings":
            from nexus.intelligence.scan_service import open_findings

            rows = open_findings(db, _full(settings, args.repo),
                                 "info" if args.all else "probable")
            for f in rows:
                loc = f"{f.path}:{f.line}" if f.line else (f.path or "-")
                print(f"[{f.confidence:<9} {f.severity:<8}] {f.tool:<10} {f.rule:<24} {loc}")
                print(f"    {f.message[:160]}")
            print(f"{len(rows)} findings")
            return 0
        if args.command == "serve":
            import uvicorn

            from nexus.api.app import create_app

            uvicorn.run(create_app(settings, db), host=settings.api_host,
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
