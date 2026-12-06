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
