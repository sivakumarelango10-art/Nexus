"""Opt-in live checks against the real GitHub API (read-only). Run: uv run pytest -m live"""

import os

import pytest

from nexus.config import Settings
from nexus.db.session import Database
from nexus.github.auth import resolve_read_credential
from nexus.github.client import GitHubClient
from nexus.inventory.service import run_discovery

pytestmark = [pytest.mark.live, pytest.mark.anyio]


async def test_live_list_only_discovery(tmp_path) -> None:  # type: ignore[no-untyped-def]
    settings = Settings.load()
    db = Database(f"sqlite:///{(tmp_path / 'live.db').as_posix()}")
    db.create_all()
    cred = resolve_read_credential(settings.github_auth_mode, os.environ)
    async with GitHubClient(cred, settings.github_api_url) as client:
        result = await run_discovery(db, client, settings.github_owner, enrich=False)
    db.dispose()
    assert result.status == "succeeded", result.error
    assert result.repos_seen > 0
