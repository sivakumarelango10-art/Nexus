"""Policy-gated GitHub writer (Phase 5+). Protected path: NEXUS may never patch this file itself.

Design rules (SECURITY_MODEL §2):
- Every mutating call is checked by `WritePolicy` *before* the request is sent.
- Commits are built with the Git Data API (blobs → tree → commit → ref). The token never reaches a
  git process, a remote URL or a command line.
- Ref updates are always `force: false`. The default branch is never written, except for the initial
  content of a repository this writer created itself, for the dedicated sandbox fixture, and for
  the owner's daily log repository (`NEXUS_DAILY_COMMIT_REPO`, private): there only new
  `logs/YYYY-MM-DD.md` files are added, never a change or deletion (owner request 2026-12-12).
- Branch deletion is limited to `nexus/*` branches (rollback / post-merge cleanup).
- Opening a PR, merging and creating a repository also pass the autonomy policy
  (core/policy/autonomy.py): where it asks for a person, an approval pinned to exactly this
  patch, head SHA or repository name must exist, whoever the caller is.
- There is no code path that deletes a repository, rewrites history or edits branch protection.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import difflib
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from nexus import __version__, audit
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.core.policy.risk import TIERS, FileChange, classify_changes
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import (
    API_VERSION,
    RATE_LIMIT_BODY_TOKENS,
    GitHubError,
    RateLimitExhausted,
)

log = logging.getLogger(__name__)
ACTOR = "github-writer"
MAX_FILE_BYTES = 1_000_000
DAILY_LOG_PATH = re.compile(r"^logs/\d{4}-\d{2}-\d{2}\.md$")


def _rate_limited(resp: httpx.Response, message: str) -> bool:
    """GitHub's primary (remaining 0), HTTP 429, and secondary/abuse limits."""
    if resp.status_code not in (403, 429):
        return False
    if resp.status_code == 429:
        return True
    if resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers:
        return True
    body = f"{message}\n{resp.text[:1000]}".lower()
    return any(tok in body for tok in RATE_LIMIT_BODY_TOKENS)


@dataclass(frozen=True)
class CommitResult:
    sha: str
    tree: str
    files: int


class GitHubWriter:
    def __init__(self, credential: GitHubCredential, policy: WritePolicy, db: Database,
                 base_url: str = "https://api.github.com", timeout_s: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not credential.authenticated:
            raise PolicyViolation("writes require an authenticated GitHub credential")
        if credential.mode is not AuthMode.ENV_TOKEN:
            raise PolicyViolation(
                "autonomous GitHub writes require NEXUS_GITHUB_TOKEN (gh_cli and anonymous "
                "credentials are prohibited)"
            )
        if credential.purpose != "write":
            scope = f"{credential.purpose}-only" if credential.purpose else "untagged"
            raise PolicyViolation(
                f"GitHub {scope} credential cannot be used for write operations "
                "(explicit write credential required)"
            )
        self.policy = policy
        self.db = db
        self._created: set[str] = set()
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_s, transport=transport,
            headers={"Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": f"nexus-ai/{__version__}", **credential.headers()})

    async def __aenter__(self) -> GitHubWriter:
        return self

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ plumbing
    async def _call(self, method: str, path: str, json: dict[str, Any] | None = None,
                    ok: tuple[int, ...] = (200, 201), retries: int = 0) -> Any:
        for attempt in range(retries + 1):
            try:
                resp = await self._http.request(method, path, json=json)
            except httpx.TransportError as exc:
                raise GitHubError(0, f"network error: {exc.__class__.__name__}", path) from exc
            if resp.status_code in ok:
                return resp.json() if resp.content else {}
            if attempt < retries and resp.status_code in (404, 409, 502, 503):
                await asyncio.sleep(1.5 * (attempt + 1))  # fresh repos need a moment
                continue
            try:
                parsed = resp.json()
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("message") is not None:
                message = str(parsed["message"])[:300]
            else:
                message = (resp.text or resp.reason_phrase)[:300]
            if _rate_limited(resp, message):
                # transient: the caller keeps its state (an approval is not used up) and the
                # next cycle tries again; never retried in a loop here
                raise RateLimitExhausted(resp.status_code, f"GitHub rate limit: {message}", path)
            raise GitHubError(resp.status_code, message, path)
        raise GitHubError(0, "unreachable", path)  # pragma: no cover

    def _audit(self, action: str, target: str, details: dict[str, Any]) -> None:
        with self.db.session() as s:
            audit.append(s, ACTOR, action, target, details)

    @staticmethod
    def _repo(full_name: str) -> str:
        owner, name = full_name.split("/", 1)
        return f"/repos/{quote(owner)}/{quote(name)}"

    # ------------------------------------------------------------------ reads used by writes
    async def ref_sha(self, full_name: str, branch: str) -> str | None:
        try:
            data = await self._call(
                "GET", f"{self._repo(full_name)}/git/ref/heads/{quote(branch, safe='/')}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        return str(data["object"]["sha"])

    async def login(self) -> str:
        return str((await self._call("GET", "/user"))["login"])

    async def repository(self, full_name: str) -> dict[str, Any] | None:
        try:
            return dict(await self._call("GET", self._repo(full_name)))
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise

    # ------------------------------------------------------------------ repositories
    async def create_private_repository(self, name: str, description: str, *,
                                        claimed_approval_id: int | None = None) -> dict[str, Any]:
        self.policy.check_stop()
        self.policy.require_audit_intact()
        self.policy.check_new_repo(name, private=True)
        full_name = f"{self.policy.settings.github_owner}/{name}"
        daily_log = name.lower() == self.policy.settings.daily_commit_repo.lower()
        fixture_active = (self.policy.settings.fixture_mode_enabled
                          and name.lower() == self.policy.settings.fixture_repo.lower())
        if not fixture_active and not daily_log:
            # a new repository always needs a claimed approval pinned to this exact name
            if claimed_approval_id is None:
                raise PolicyViolation(
                    "creating a repository requires an atomically claimed approval"
                )
            self.policy.check_operation(
                "create_repo",
                full_name,
                name,
                claimed_approval_id=claimed_approval_id,
                require_claimed_approval=True,
            )
        data = await self._call("POST", "/user/repos", {
            "name": name, "description": description[:300], "private": True,
            "auto_init": True, "has_wiki": False})
        if str(data.get("owner", {}).get("login", "")).lower() != \
                self.policy.settings.github_owner.lower():
            raise PolicyViolation("repository was created under an unexpected owner")
        self._created.add(full_name.lower())
        action = "github.fixture_created" if fixture_active \
            else "github.daily_log_created" if daily_log else "github.repo_created"
        self._audit(action, full_name, {"private": True, "approval_id": claimed_approval_id})
        return data

    # ------------------------------------------------------------------ branches & commits
    def _check_write(self, full_name: str, branch: str, default_branch: str) -> None:
        self.policy.check_stop()
        fresh = full_name.lower() in self._created
        if fresh and branch == default_branch:
            return  # initial content of a repo this writer just created
        if (self.policy.settings.fixture_mode_enabled and branch == default_branch
                and full_name.lower() == self.policy.settings.fixture_full_name.lower()):
            return  # opt-in sandbox fixture: seeding test defects is its purpose
        if branch == default_branch and self._is_daily_log(full_name):
            return  # the daily log; paths are checked in commit_files
        self.policy.check_branch(branch, default_branch)
        if not fresh:
            self.policy.check_branch_push_repo(full_name)

    async def create_feature_branch(
        self,
        full_name: str,
        branch: str,
        from_sha: str,
        default_branch: str,
        *,
        pin: str | None = None,
        operation_id: str | None = None,
        base_sha: str | None = None,
        parent_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
    ) -> None:
        """Create an isolated `nexus/{fix,chore,improve}/*` branch if it does not already exist."""
        self.policy.check_stop()
        self.policy.require_audit_intact()
        self.policy.check_branch_push_repo(full_name)
        self.policy.check_branch(branch, default_branch)
        if claimed_approval_id is not None:
            self.policy.check_operation(
                "branch_push",
                full_name,
                pin or diff_hash,
                branch=branch,
                commit_sha=None,
                parent_sha=parent_sha or from_sha,
                base_sha=base_sha or from_sha,
                diff_hash=diff_hash or pin,
                claimed_approval_id=claimed_approval_id,
                require_claimed_approval=True,
            )
        existing = await self.ref_sha(full_name, branch)
        if existing is not None:
            raise PolicyViolation(
                f"remote branch {branch!r} already exists on {full_name}; refusing to overwrite")
        await self._call("POST", f"{self._repo(full_name)}/git/refs",
                         {"ref": f"refs/heads/{branch}", "sha": from_sha})
        self._audit("github.branch_created", full_name, {
            "branch": branch, "from": from_sha, "operation_id": operation_id, "pin": pin,
            "approval_id": claimed_approval_id})

    async def create_branch(self, full_name: str, branch: str, from_sha: str,
                            default_branch: str, pin: str | None = None) -> None:
        self.policy.check_stop()
        self.policy.require_audit_intact()
        self.policy.check_repo(full_name)
        self.policy.check_branch(branch, default_branch)
        self.policy.check_operation("branch_push", full_name, pin)
        existing = await self.ref_sha(full_name, branch)
        if existing is not None:
            raise PolicyViolation(
                f"remote branch {branch!r} already exists on {full_name}; refusing to overwrite")
        await self._call("POST", f"{self._repo(full_name)}/git/refs",
                         {"ref": f"refs/heads/{branch}", "sha": from_sha})
        self._audit("github.branch_created", full_name, {"branch": branch, "from": from_sha})

    async def commit_files(
        self,
        full_name: str,
        branch: str,
        default_branch: str,
        expected_head: str,
        files: dict[str, str | None],
        message: str,
        *,
        pin: str | None = None,
        base_sha: str | None = None,
        parent_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
    ) -> CommitResult:
        """Commit text files (None = delete) on top of `expected_head`; refuses if it moved."""
        self.policy.require_audit_intact()
        self._check_write(full_name, branch, default_branch)
        if not files:
            raise PolicyViolation("empty commit refused")
        for path in files:
            if path.startswith("/") or ".." in path.split("/") or path.startswith(".git/"):
                raise PolicyViolation(f"refused path {path!r}")
        fresh = full_name.lower() in self._created
        fixture_default = (
            self.policy.settings.fixture_mode_enabled
            and branch == default_branch
            and full_name.lower() == self.policy.settings.fixture_full_name.lower()
        )
        daily = branch == default_branch and self._is_daily_log(full_name)
        if daily:
            for path, content in files.items():
                if content is None or not DAILY_LOG_PATH.match(path):
                    raise PolicyViolation(
                        f"the daily log only takes new logs/YYYY-MM-DD.md files, not {path!r}")
        repo = self._repo(full_name)
        if daily:
            for path in files:  # add only: an existing day's log is never rewritten
                try:
                    await self._call("GET", f"{repo}/contents/{quote(path)}?ref={quote(branch)}")
                except GitHubError as exc:
                    if exc.status == 404:
                        continue
                    raise
                raise PolicyViolation(f"{path} already exists in the daily log")
        current = await self.ref_sha(full_name, branch)
        if current != expected_head:
            raise PolicyViolation(f"{branch} moved ({current} != {expected_head}); not committing")
        if not fresh and not daily and not fixture_default:
            changes: list[FileChange] = []
            for path, content in sorted(files.items()):
                exists = True
                old_text: str | None = None
                try:
                    old_data = await self._call(
                        "GET", f"{repo}/contents/{quote(path, safe='/')}?ref={quote(expected_head)}"
                    )
                except GitHubError as exc:
                    if exc.status == 404:
                        exists = False
                    else:
                        raise
                else:
                    if (
                        not isinstance(old_data, dict)
                        or old_data.get("encoding") != "base64"
                        or not isinstance(old_data.get("content"), str)
                    ):
                        raise PolicyViolation(
                            f"cannot safely measure change size for existing file {path!r}: "
                            "unsupported contents response or encoding"
                        )
                    raw_b64 = "".join(old_data["content"].split())
                    try:
                        old_text = base64.b64decode(raw_b64, validate=True).decode(
                            "utf-8", errors="strict"
                        )
                    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
                        raise PolicyViolation(
                            f"cannot safely measure change size for existing file {path!r}: "
                            "unreadable or non-UTF-8 content"
                        ) from exc
                if content is None:
                    removed = (
                        len(old_text.replace("\r\n", "\n").splitlines())
                        if exists and old_text is not None
                        else 0
                    )
                    changes.append(FileChange(path=path, added=0, removed=removed, deleted=True))
                elif not exists:
                    added = len(content.replace("\r\n", "\n").splitlines())
                    changes.append(FileChange(path=path, added=added, removed=0, created=True))
                else:
                    if old_text is None:
                        raise PolicyViolation(
                            f"cannot safely measure change size for existing file {path!r}: "
                            "missing decoded content"
                        )
                    diff_lines = list(
                        difflib.unified_diff(
                            old_text.replace("\r\n", "\n").splitlines(keepends=True),
                            content.replace("\r\n", "\n").splitlines(keepends=True),
                            n=0,
                        )
                    )
                    added = sum(
                        1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")
                    )
                    removed = sum(
                        1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")
                    )
                    changes.append(FileChange(path=path, added=added, removed=removed))
            change_risk = classify_changes(changes)
            if change_risk.tier == "critical":
                raise PolicyViolation(
                    f"critical-risk commit on {full_name} is prohibited: "
                    + "; ".join(change_risk.reasons)
                )
            total_lines = sum(c.added + c.removed for c in changes)
            pol = self.policy.autonomy.effective(full_name)
            exceeds_limit = (
                TIERS.index(change_risk.tier) > TIERS.index(pol.max_risk)
                or len(files) > pol.max_files
                or total_lines > pol.max_lines
            )
            if (
                claimed_approval_id is not None
                or exceeds_limit
                or pol.operations["branch_push"].permission == "approval"
            ):
                eff_pin = pin or diff_hash
                if not eff_pin or claimed_approval_id is None:
                    raise PolicyViolation(
                        f"branch_push commit on {full_name} exceeds automatic limits "
                        f"(risk={change_risk.tier}, max_risk={pol.max_risk}, "
                        f"files={len(files)}, max_files={pol.max_files}, "
                        f"lines={total_lines}, max_lines={pol.max_lines}); "
                        "an atomically claimed branch_push approval is required"
                    )
                self.policy.check_operation(
                    "branch_push",
                    full_name,
                    eff_pin,
                    branch=branch,
                    commit_sha=None,
                    parent_sha=parent_sha or expected_head,
                    base_sha=base_sha or expected_head,
                    diff_hash=diff_hash or eff_pin,
                    claimed_approval_id=claimed_approval_id,
                    require_claimed_approval=True,
                )
        base_commit = await self._call("GET", f"{repo}/git/commits/{expected_head}", retries=3)
        entries: list[dict[str, Any]] = []
        for path, content in sorted(files.items()):
            if content is None:
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            raw = content.encode("utf-8")
            if len(raw) > MAX_FILE_BYTES:
                raise PolicyViolation(f"{path} exceeds {MAX_FILE_BYTES} bytes")
            blob = await self._call("POST", f"{repo}/git/blobs", {
                "content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"})
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = await self._call("POST", f"{repo}/git/trees",
                                {"base_tree": base_commit["tree"]["sha"], "tree": entries})
        commit = await self._call("POST", f"{repo}/git/commits", {
            "message": message, "tree": tree["sha"], "parents": [expected_head]})
        self.policy.check_stop()
        await self._call("PATCH", f"{repo}/git/refs/heads/{quote(branch, safe='/')}",
                         {"sha": commit["sha"], "force": False})
        self._audit("github.commit", full_name, {"branch": branch, "sha": commit["sha"],
                                                 "parent": expected_head,
                                                 "files": sorted(files)})
        return CommitResult(str(commit["sha"]), str(tree["sha"]), len(files))

    def _is_daily_log(self, full_name: str) -> bool:
        return full_name.lower() == self.policy.settings.daily_commit_full_name.lower()

    async def delete_branch(self, full_name: str, branch: str, default_branch: str, *,
                            authorized: bool = False) -> None:
        self.policy.require_audit_intact()
        self.policy.check_delete_branch(full_name, branch, default_branch, authorized=authorized)
        await self._call("DELETE",
                         f"{self._repo(full_name)}/git/refs/heads/{quote(branch, safe='/')}",
                         ok=(204, 200, 422))
        self._audit("github.branch_deleted", full_name, {"branch": branch})

    # ------------------------------------------------------------------ pull requests
    async def open_pull_request(
        self,
        full_name: str,
        head: str,
        base: str,
        title: str,
        body: str,
        pin: str | None = None,
        *,
        head_sha: str | None = None,
        parent_sha: str | None = None,
        base_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
    ) -> dict[str, Any]:
        """`pin` binds to the verified commit/diff; where policy requires approval, one
        pinned to this exact change must exist."""
        self.policy.check_stop()
        self.policy.require_audit_intact()
        self.policy.check_contribution_repo(full_name)
        self.policy.check_branch(head, base)
        self.policy.check_operation(
            "open_pr",
            full_name,
            pin,
            branch=head,
            commit_sha=head_sha,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            claimed_approval_id=claimed_approval_id,
            require_claimed_approval=True,
        )
        self.policy.check_pr_budget()
        pr = await self._call("POST", f"{self._repo(full_name)}/pulls", {
            "title": title[:240], "head": head, "base": base, "body": body[:60_000],
            "draft": False, "maintainer_can_modify": False})
        self._audit("github.pr_opened", full_name, {
            "number": pr["number"], "head": head, "head_sha": head_sha,
            "diff_hash": diff_hash, "pin": pin,
            "approval_id": claimed_approval_id})
        return pr

    async def comment(self, full_name: str, number: int, body: str) -> None:
        self.policy.require_audit_intact()
        self.policy.check_contribution_repo(full_name)
        await self._call("POST", f"{self._repo(full_name)}/issues/{number}/comments",
                         {"body": body[:60_000]})
        self._audit("github.comment", full_name, {"number": number, "length": len(body)})

    async def merge_pull_request(
        self,
        full_name: str,
        number: int,
        expected_head_sha: str,
        title: str,
        *,
        force: bool = False,
        branch: str | None = None,
        parent_sha: str | None = None,
        base_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
    ) -> str:
        """Squash-merge, pinned to the verified head SHA (GitHub refuses if it changed)."""
        if force:
            raise PolicyViolation("force merging / history rewriting is prohibited")
        self.policy.check_stop()
        self.policy.require_audit_intact()
        self.policy.check_merge_allowed(
            full_name,
            expected_head_sha,
            branch=branch,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            claimed_approval_id=claimed_approval_id,
            require_claimed_approval=True,
        )
        data = await self._call("PUT", f"{self._repo(full_name)}/pulls/{number}/merge", {
            "merge_method": "squash", "sha": expected_head_sha, "commit_title": title[:240]})
        if not data.get("merged"):
            raise GitHubError(409, str(data.get("message", "not merged")), "merge")
        self._audit("github.pr_merged", full_name, {
            "number": number, "sha": data.get("sha"),
            "head": expected_head_sha, "approval_id": claimed_approval_id})
        return str(data["sha"])
