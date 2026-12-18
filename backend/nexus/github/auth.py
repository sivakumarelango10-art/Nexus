"""GitHub credential resolution.

Order (mode ``auto``): environment token → ``gh auth token`` → anonymous.
The token is kept in memory only and never appears in ``repr``, logs, the DB or the audit log.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

ENV_TOKEN_VARS = ("NEXUS_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
CLONE_ENV_TOKEN_VARS = ("NEXUS_GITHUB_CLONE_TOKEN",)


class AuthMode(StrEnum):
    ENV_TOKEN = "env_token"  # noqa: S105 - mode label, not a credential
    GH_CLI = "gh_cli"
    ANONYMOUS = "anonymous"


class CredentialError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitHubCredential:
    mode: AuthMode
    _token: str | None = field(default=None, repr=False)

    @property
    def authenticated(self) -> bool:
        return self._token is not None

    def secret_value(self) -> str | None:
        """Return the raw token for ephemeral HTTP header or subprocess askpass injection only."""
        return self._token

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def __repr__(self) -> str:  # never expose the token
        return f"GitHubCredential(mode={self.mode.value}, token={'<set>' if self._token else None})"

    __str__ = __repr__


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _default_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
    # Fixed argument list, no shell: `gh auth token` prints the stored token for the active host.
    return subprocess.run(  # noqa: S603
        args, capture_output=True, text=True, timeout=15, check=False
    )


def token_from_gh_cli(runner: Runner | None = None) -> str | None:
    gh = shutil.which("gh") if runner is None else "gh"
    if gh is None:
        return None
    try:
        result = (runner or _default_runner)([gh, "auth", "token", "--hostname", "github.com"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        return None
    return token


def resolve_credential(
    mode: str, env: Mapping[str, str], runner: Runner | None = None
) -> GitHubCredential:
    if mode == "github_app":
        raise CredentialError(
            "GITHUB_AUTH_MODE=github_app is planned for Phase 9 and not implemented yet; "
            "use 'auto' or 'gh_cli'."
        )
    if mode == "anonymous":
        return GitHubCredential(AuthMode.ANONYMOUS)

    if mode == "auto":
        for var in ENV_TOKEN_VARS:
            value = (env.get(var) or "").strip()
            if value:
                return GitHubCredential(AuthMode.ENV_TOKEN, value)

    token = token_from_gh_cli(runner)
    if token:
        return GitHubCredential(AuthMode.GH_CLI, token)
    if mode == "gh_cli":
        raise CredentialError(
            "GitHub CLI is not authenticated. Run `gh auth login` (browser flow) and retry."
        )
    return GitHubCredential(AuthMode.ANONYMOUS)


def resolve_clone_credential(
    mode: str, env: Mapping[str, str], runner: Runner | None = None
) -> GitHubCredential:
    """Resolve read credential for git clone/fetch only.

    Checks ``CLONE_ENV_TOKEN_VARS`` (e.g. ``NEXUS_GITHUB_CLONE_TOKEN``) first so a dedicated
    read-only clone token can be provided without ever qualifying as a write credential in
    ``resolve_credential()``.
    """
    if mode == "auto":
        for var in CLONE_ENV_TOKEN_VARS:
            value = (env.get(var) or "").strip()
            if value:
                return GitHubCredential(AuthMode.ENV_TOKEN, value)
    return resolve_credential(mode, env, runner)
