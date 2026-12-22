from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient

OWNER = "sivakumarelango10-art"
FAKE_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2  # 40 chars, fake

_ISOLATED_HOST_ENV_VARS = (
    "NEXUS_ROOT",
    "NEXUS_DATA_DIR",
    "NEXUS_DATABASE_URL",
    "NEXUS_GITHUB_TOKEN",
    "NEXUS_GITHUB_CLONE_TOKEN",
    "NEXUS_GITHUB_READ_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "NEXUS_SCAN_ALLOWLIST",
    "NEXUS_WRITE_ALLOWLIST",
    "NEXUS_BRANCH_PUSH_ENABLED",
    "NEXUS_BRANCH_PUSH_ALLOWLIST",
    "NEXUS_DAILY_CHECK",
)


@pytest.fixture(autouse=True)
def _isolate_host_nexus_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent host-level NEXUS/GitHub env vars (e.g. scratch NEXUS_DATABASE_URL) from leaking
    into tests or test subprocesses that only override NEXUS_DATA_DIR."""
    for name in _ISOLATED_HOST_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_real_alerts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Tests never pop real Windows toasts or open real SMTP connections. Tests that check a
    channel inject their own runner / smtp_factory / transport, which bypasses these guards."""
    from nexus.execution.process import ProcessResult

    toasts: list[dict[str, str]] = []

    def fake_toast(args: Any, **kwargs: Any) -> ProcessResult:
        env = kwargs.get("env") or {}
        toasts.append({k: v for k, v in env.items() if k.startswith("NEXUS_TOAST_")})
        return ProcessResult(tuple(args), 0, "", "")

    def refuse_smtp(*_a: Any, **_k: Any) -> Any:
        raise OSError("real SMTP is disabled in tests")

    # tests never call a real Ollama for embeddings; memory tests inject a fake embedder
    monkeypatch.setattr("nexus.memory.embeddings.OllamaEmbedder.embed",
                        lambda self, texts, *, query: None)
    # tests never start Docker Desktop; the cycle's Docker check reports "up" unless a test
    # overrides it (docker_host tests inject their own sandbox and launcher)
    def refuse_launch(_exe: Any) -> None:
        raise OSError("starting Docker Desktop is disabled in tests")

    monkeypatch.setattr("nexus.execution.docker_host._launch", refuse_launch)
    monkeypatch.setattr("nexus.orchestrator.cycle._docker_preflight",
                        lambda _s, _db: {"available": True, "started": False,
                                         "detail": "stubbed in tests"})
    async def no_self_care(_s: Any, _db: Any) -> None:
        """Tests of the cycle never ask GitHub for a newer NEXUS (test_self_care.py does)."""

    monkeypatch.setattr("nexus.orchestrator.cycle._look_after_self", no_self_care)
    monkeypatch.setattr("nexus.orchestrator.cycle._cache_housekeeping",
                        lambda _s, _db: {"stubbed": True})
    # catch-up conditions: tests never probe the real battery or network; a test that checks
    # them passes its own `conditions`
    from nexus.orchestrator import conditions as conditions_mod

    monkeypatch.setattr(
        "nexus.orchestrator.conditions.recovery_conditions",
        lambda s: conditions_mod.evaluate(s, conditions_mod.Power(True, 100), True))
    monkeypatch.setattr("nexus.orchestrator.conditions.internet_available",
                        lambda _s, _timeout_s=5.0: True)
    # the daily contribution check never asks the real GitHub in tests; its own tests pass a
    # fake `fetch` or transport
    async def no_github(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("GitHub is not asked in tests")

    monkeypatch.setattr("nexus.ops.daily_contribution.fetch_counts", no_github)
    # no test ever deploys the public status page; publish tests pass their own runner
    def refuse_deploy(*_a: Any, **_k: Any) -> Any:
        raise OSError("deploying the status page is disabled in tests")

    monkeypatch.setattr("nexus.ops.snapshot._run", refuse_deploy)
    # the health check never probes or starts the owner's real API and dashboard in tests
    monkeypatch.setattr("nexus.ops.services.ensure_services",
                        lambda _s, _db, **_k: {"action": "stubbed in tests"})
    monkeypatch.setattr("nexus.notify.channels.run", fake_toast)
    # channel & vault secrets come from test overrides only, never real Credential Manager
    def _refuse_real_keyring_write(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("real Windows Credential Manager mutations are disabled in tests")

    monkeypatch.setattr("nexus.notify.channels._keyring_get", lambda _name: None)
    monkeypatch.setattr("keyring.get_password", lambda _svc, _name: None)
    monkeypatch.setattr("keyring.set_password", _refuse_real_keyring_write)
    monkeypatch.setattr("keyring.delete_password", _refuse_real_keyring_write)
    monkeypatch.setattr("smtplib.SMTP", refuse_smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", refuse_smtp)
    return toasts


_REAL_DATA_DIR = (Path(__file__).resolve().parents[1] / "data").resolve()


@pytest.fixture(autouse=True)
def _no_writes_to_the_real_log() -> Iterator[None]:
    """`cli.main` calls `configure_logging(settings.log_dir)`, which installs a file handler on
    the root logger. Before this guard, a test that ran the CLI without `NEXUS_DATA_DIR` pointed
    that handler at the owner's data/logs/nexus.jsonl, and every later test in the session wrote
    fake events ("Disk full", approvals for made-up repos) into the real operational log.
    Each test now gets the root logger back as it found it, and fails if it aimed a handler at
    the real data directory."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    added = [h for h in root.handlers if h not in handlers]
    leaked = [h.baseFilename for h in added if isinstance(h, logging.FileHandler)
              and Path(h.baseFilename).resolve().is_relative_to(_REAL_DATA_DIR)]
    for h in added:
        root.removeHandler(h)
        h.close()
    for h in handlers:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)
    assert not leaked, f"test logged into the real data directory: {leaked}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db(tmp_path) -> Database:  # type: ignore[no-untyped-def]
    database = Database(f"sqlite:///{(tmp_path / 'nexus.db').as_posix()}")
    database.create_all()
    yield database  # type: ignore[misc]
    database.dispose()


def repo_json(name: str, *, owner: str = OWNER, rid: int, private: bool = False,
              fork: bool = False, archived: bool = False, language: str | None = "Python",
              description: str | None = None, topics: list[str] | None = None,
              push: bool | None = True, pushed_at: str = "2026-11-30T10:00:00Z",
              default_branch: str = "main", homepage: str | None = None,
              open_issues: int = 3) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": rid, "name": name, "full_name": f"{owner}/{name}", "owner": {"login": owner},
        "html_url": f"https://github.com/{owner}/{name}", "description": description,
        "homepage": homepage, "topics": topics or [], "private": private,
        "visibility": "private" if private else "public", "fork": fork, "archived": archived,
        "disabled": False, "is_template": False, "default_branch": default_branch,
        "language": language, "size": 120, "stargazers_count": 1,
        "open_issues_count": open_issues, "pushed_at": pushed_at,
        "created_at": "2025-01-01T00:00:00Z", "updated_at": pushed_at,
    }
    if push is not None:
        data["permissions"] = {"admin": push, "maintain": push, "push": push, "triage": True,
                               "pull": True}
    return data


@dataclass
class FakeGitHub:
    """Minimal, stateful fake of the GitHub REST API (read endpoints only)."""

    repos: list[dict[str, Any]]
    login: str = OWNER
    page_size: int = 2
    remaining: int = 5000
    empty_repos: set[str] = field(default_factory=set)
    requests: list[httpx.Request] = field(default_factory=list)
    fail_once: dict[str, int] = field(default_factory=dict)
    exhaust_on: str | None = None  # path at which the server suddenly reports 0 remaining
    files: dict[str, dict[str, str]] = field(default_factory=dict)  # full_name -> path -> text
    extra_paths: dict[str, list[str]] = field(default_factory=dict)  # tree-only paths

    def _resp(
        self, status: int, body: Any, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        self.remaining = max(self.remaining - 1, 0)
        h = {"x-ratelimit-remaining": str(self.remaining), "x-ratelimit-limit": "5000",
             "x-ratelimit-reset": "1999999999", **(headers or {})}
        return httpx.Response(status, content=json.dumps(body), headers=h)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.fail_once and self.fail_once[path] > 0:
            self.fail_once[path] -= 1
            return self._resp(502, {"message": "Bad Gateway"})
        if self.exhaust_on and path == self.exhaust_on:
            self.remaining = 0
            return httpx.Response(403, content=b'{"message": "API rate limit exceeded"}',
                                  headers={"x-ratelimit-remaining": "0"})
        if self.remaining <= 0:
            return self._resp(403, {"message": "API rate limit exceeded"})
        authed = "authorization" in request.headers
        if path == "/user":
            return self._resp(200, {"login": self.login}) if authed else self._resp(
                401, {"message": "Requires authentication"})
        if path == "/rate_limit":
            return self._resp(200, {"resources": {"core": {"limit": 5000,
                                                           "remaining": self.remaining}}})
        if path in ("/user/repos", f"/users/{OWNER}/repos"):
            visible = self.repos if (authed and path == "/user/repos") else [
                r for r in self.repos if not r["private"] and r["owner"]["login"] == OWNER]
            visible = [{k: v for k, v in r.items() if authed or k != "permissions"}
                       for r in visible]
            page = int(request.url.params.get("page", "1"))
            start = (page - 1) * self.page_size
            chunk = visible[start:start + self.page_size]
            headers = {}
            if start + self.page_size < len(visible):
                nxt = request.url.copy_set_param("page", str(page + 1))
                headers["link"] = f'<{nxt}>; rel="next"'
            return self._resp(200, chunk, headers)

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", path)
        if m:
            full = f"{m.group(1)}/{m.group(2)}"
            rest = m.group(3) or ""
            empty = full in self.empty_repos
            if rest == "/languages":
                return self._resp(200, {} if empty else {"Python": 9000, "Shell": 1000})
            if rest.startswith("/branches/"):
                if empty:
                    return self._resp(404, {"message": "Branch not found"})
                return self._resp(200, {"name": rest.split("/")[-1], "protected": True,
                                        "commit": {"sha": "a" * 40, "commit": {
                                            "message": "fix: something\n\nbody",
                                            "committer": {"date": "2026-11-29T08:00:00Z"}}}})
            if rest == "/branches":
                if empty:
                    return self._resp(200, [])
                last = request.url.copy_set_param("page", "4")
                return self._resp(200, [{"name": "main"}], {"link": f'<{last}>; rel="last"'})
            if rest == "/pulls":
                return self._resp(200, [{"number": 1}])
            if rest.startswith("/git/trees/"):
                if empty:
                    return self._resp(409, {"message": "Git Repository is empty."})
                files = self.files.get(full, {})
                return self._resp(200, {"truncated": False, "tree": [
                    {"path": p, "type": "blob"} for p in [*files, *self.extra_paths.get(full, [])]
                ]})
            if rest.startswith("/contents/"):
                content = self.files.get(full, {}).get(rest.removeprefix("/contents/"))
                if content is None:
                    return self._resp(404, {"message": "Not Found"})
                return self._resp(200, {"encoding": "base64", "size": len(content),
                                        "content": base64.b64encode(content.encode()).decode()})
            if rest == "/actions/workflows":
                return self._resp(200, {"total_count": 0 if empty else 2, "workflows": []})
        return self._resp(404, {"message": "Not Found"})

    def client(self, authenticated: bool = True) -> GitHubClient:
        cred = (
            GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
            if authenticated
            else GitHubCredential(AuthMode.ANONYMOUS)
        )

        async def no_sleep(_s: float) -> None:
            return None

        return GitHubClient(cred, "https://api.github.test",
                            transport=httpx.MockTransport(self.handler), sleep=no_sleep)


@pytest.fixture
def fake_portfolio() -> Callable[[], FakeGitHub]:
    def make() -> FakeGitHub:
        return FakeGitHub(repos=[
            repo_json("agent-sinc", rid=1, description="LLM agent orchestration with Ollama",
                      topics=["ai", "agents"]),
            repo_json("storeside", rid=2, language="TypeScript",
                      description="Next.js ecommerce store front", homepage="https://example.test"),
            repo_json("secret-lab", rid=3, private=True, language="Python",
                      description="private prototype"),
            repo_json("old-site", rid=4, archived=True, language="HTML"),
            repo_json("forked-lib", rid=5, fork=True, language="Go"),
            repo_json("empty-repo", rid=6, language=None),
        ], empty_repos={f"{OWNER}/empty-repo"}, files={
            f"{OWNER}/agent-sinc": {
                "backend/requirements.txt": "fastapi==0.115\nopenai>=1.0\n",
                "frontend/package.json": json.dumps(
                    {"dependencies": {"next": "15", "react": "19"}}),
            },
            f"{OWNER}/storeside": {
                "package.json": json.dumps({"dependencies": {"next": "15", "react": "19"},
                                            "devDependencies": {"tailwindcss": "4"}}),
            },
        }, extra_paths={f"{OWNER}/storeside": ["node_modules/three/package.json"]})
    return make
