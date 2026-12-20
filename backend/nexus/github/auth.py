"""GitHub credential resolution.

Strict role-specific tokens (``NEXUS_GITHUB_READ_TOKEN``, ``NEXUS_GITHUB_CLONE_TOKEN``,
``NEXUS_GITHUB_TOKEN``) resolve from process environment first, then Windows Credential Manager
(service ``nexus-ai``), and never fall back to ``gh auth token``, ``GH_TOKEN``, or
``GITHUB_TOKEN``. Tokens are kept in memory only and never appear in ``repr``, logs, the DB, or
the audit log.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from nexus.ai import keys as _keys_mod

ENV_TOKEN_VARS = ("NEXUS_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
WRITE_ENV_TOKEN_VARS = ("NEXUS_GITHUB_TOKEN",)
READ_ENV_TOKEN_VARS = ("NEXUS_GITHUB_READ_TOKEN",)
CLONE_ENV_TOKEN_VARS = ("NEXUS_GITHUB_CLONE_TOKEN",)
SUBPROCESS_BLOCKED_GITHUB_ENV_VARS: frozenset[str] = frozenset({
    *ENV_TOKEN_VARS,
    *READ_ENV_TOKEN_VARS,
    *CLONE_ENV_TOKEN_VARS,
    "_NEXUS_GIT_CLONE_TOKEN",
    "_NEXUS_GIT_CLONE_HOST",
    "_NEXUS_GIT_CLONE_SCHEME",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
})
_SUPPORTED_CREDENTIAL_MODES = frozenset({"auto", "gh_cli", "anonymous", "github_app"})


def strip_github_credential_env(
    env: Mapping[str, str], *, extra_blocked: Iterable[str] = ()
) -> dict[str, str]:
    """Return a copy of ``env`` with all GitHub and askpass variables removed."""
    blocked = SUBPROCESS_BLOCKED_GITHUB_ENV_VARS | frozenset(k.upper() for k in extra_blocked)
    return {k: v for k, v in env.items() if k.upper() not in blocked}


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
    purpose: str | None = None

    @property
    def authenticated(self) -> bool:
        return self._token is not None

    def secret_value(self) -> str | None:
        """Return the raw token for ephemeral HTTP header or subprocess askpass injection only."""
        return self._token

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def __repr__(self) -> str:  # never expose the token
        scope = f", purpose={self.purpose}" if self.purpose else ""
        return (
            f"GitHubCredential(mode={self.mode.value}, "
            f"token={'<set>' if self._token else None}{scope})"
        )

    __str__ = __repr__


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
KeyringLookup = Callable[[str], str | None]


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


def _lookup_secret(
    var: str,
    env: Mapping[str, str],
    *,
    use_keyring: bool,
    keyring_get: KeyringLookup | None,
    allow_keyring: bool,
) -> str | None:
    env_val = (env.get(var) or "").strip()
    if env_val:
        return env_val
    if use_keyring and allow_keyring:
        lookup = keyring_get if keyring_get is not None else _keys_mod._keyring_get
        try:
            kr_val = (lookup(var) or "").strip()
        except Exception:  # noqa: BLE001 - credential store failure fails closed
            return None
        if kr_val:
            return kr_val
    return None


def _resolve_strict_token(
    mode: str,
    env: Mapping[str, str],
    env_vars: tuple[str, ...],
    *,
    purpose: str,
    purpose_tag: str,
    missing_error: str,
    distinct_from: tuple[str, ...] = (),
    use_keyring: bool = True,
    keyring_get: KeyringLookup | None = None,
) -> GitHubCredential:
    """Resolve an explicit role token from env then Credential Manager with no fallback."""
    normalized = (mode or "").strip().lower()
    expected = " or ".join(env_vars)
    if normalized == "github_app":
        raise CredentialError(
            f"GITHUB_AUTH_MODE=github_app is planned for Phase 9 and not implemented yet; "
            f"{purpose} requires mode 'auto' with {expected}."
        )
    if normalized != "auto":
        raise CredentialError(
            f"unsupported {purpose} auth mode {mode!r}; only 'auto' with {expected} is "
            "allowed (fallback to gh auth token or anonymous mode is disabled)"
        )
    for var in env_vars:
        value = _lookup_secret(
            var,
            env,
            use_keyring=use_keyring,
            keyring_get=keyring_get,
            allow_keyring=var in _keys_mod.GITHUB_TOKEN_ROLES,
        )
        if value:
            for other in distinct_from:
                other_val = _lookup_secret(
                    other,
                    env,
                    use_keyring=use_keyring,
                    keyring_get=keyring_get,
                    allow_keyring=other in _keys_mod.GITHUB_TOKEN_ROLES,
                )
                if other_val and other_val == value:
                    raise CredentialError(
                        f"conflicting GitHub credentials: {var} must not reuse the same token "
                        f"as {other}"
                    )
            return GitHubCredential(AuthMode.ENV_TOKEN, value, purpose=purpose_tag)
    raise CredentialError(missing_error)


def resolve_credential(
    mode: str, env: Mapping[str, str], runner: Runner | None = None
) -> GitHubCredential:
    """Resolve general/write GitHub credentials (never reads clone-only or read-only vars)."""
    normalized = (mode or "").strip().lower()
    if normalized == "github_app":
        raise CredentialError(
            "GITHUB_AUTH_MODE=github_app is planned for Phase 9 and not implemented yet; "
            "use 'auto' or 'gh_cli'."
        )
    if normalized not in _SUPPORTED_CREDENTIAL_MODES:
        raise CredentialError(f"unsupported GitHub authentication mode {mode!r}")
    if normalized == "anonymous":
        return GitHubCredential(AuthMode.ANONYMOUS)

    if normalized == "auto":
        for var in ENV_TOKEN_VARS:
            value = (env.get(var) or "").strip()
            if value:
                return GitHubCredential(AuthMode.ENV_TOKEN, value)

    token = token_from_gh_cli(runner)
    if token:
        return GitHubCredential(AuthMode.GH_CLI, token)
    if normalized == "gh_cli":
        raise CredentialError(
            "GitHub CLI is not authenticated. Run `gh auth login` (browser flow) and retry."
        )
    return GitHubCredential(AuthMode.ANONYMOUS)


def resolve_read_credential(
    mode: str,
    env: Mapping[str, str],
    runner: Runner | None = None,
    *,
    use_keyring: bool = True,
    keyring_get: KeyringLookup | None = None,
) -> GitHubCredential:
    """Resolve an explicitly configured read-only credential for GitHub metadata reads.

    Checks ``NEXUS_GITHUB_READ_TOKEN`` in process environment first, then Windows Credential
    Manager (``nexus-ai``). Never falls back to ``gh auth token``, ``NEXUS_GITHUB_CLONE_TOKEN``,
    or general/write tokens.
    """
    _ = runner
    return _resolve_strict_token(
        mode,
        env,
        READ_ENV_TOKEN_VARS,
        purpose="metadata read",
        purpose_tag="read",
        distinct_from=("NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_TOKEN"),
        missing_error=(
            "metadata read authentication requires NEXUS_GITHUB_READ_TOKEN (set in environment "
            "or Windows Credential Manager via `uv run nexus keys set NEXUS_GITHUB_READ_TOKEN`); "
            "implicit fallback to gh auth token, clone tokens, or general GitHub tokens is "
            "disabled"
        ),
        use_keyring=use_keyring,
        keyring_get=keyring_get,
    )


def resolve_clone_credential(
    mode: str,
    env: Mapping[str, str],
    runner: Runner | None = None,
    *,
    use_keyring: bool = True,
    keyring_get: KeyringLookup | None = None,
) -> GitHubCredential:
    """Resolve dedicated read-only credential for git clone/fetch only.

    Checks ``NEXUS_GITHUB_CLONE_TOKEN`` in process environment first, then Windows Credential
    Manager (``nexus-ai``), and fails closed without any fallback to ``resolve_credential()``,
    general GitHub tokens, or ``gh auth token``.
    """
    _ = runner
    return _resolve_strict_token(
        mode,
        env,
        CLONE_ENV_TOKEN_VARS,
        purpose="clone/fetch",
        purpose_tag="clone",
        distinct_from=("NEXUS_GITHUB_READ_TOKEN", "NEXUS_GITHUB_TOKEN"),
        missing_error=(
            "clone/fetch authentication requires NEXUS_GITHUB_CLONE_TOKEN (set in environment "
            "or Windows Credential Manager via `uv run nexus keys set "
            "NEXUS_GITHUB_CLONE_TOKEN`); fallback to gh auth token or other GitHub tokens is "
            "disabled"
        ),
        use_keyring=use_keyring,
        keyring_get=keyring_get,
    )


def resolve_write_credential(
    mode: str,
    env: Mapping[str, str],
    runner: Runner | None = None,
    *,
    use_keyring: bool = True,
    keyring_get: KeyringLookup | None = None,
) -> GitHubCredential:
    """Resolve dedicated fail-closed credential for autonomous GitHub write operations.

    Checks ``NEXUS_GITHUB_TOKEN`` in process environment first, then Windows Credential Manager
    (``nexus-ai``), and fails closed without any fallback to ``gh auth token``, ``GH_TOKEN``,
    ``GITHUB_TOKEN``, clone, or read-only tokens.
    """
    _ = runner
    return _resolve_strict_token(
        mode,
        env,
        WRITE_ENV_TOKEN_VARS,
        purpose="write",
        purpose_tag="write",
        distinct_from=(
            "NEXUS_GITHUB_CLONE_TOKEN",
            "NEXUS_GITHUB_READ_TOKEN",
            "GH_TOKEN",
            "GITHUB_TOKEN",
        ),
        missing_error=(
            "write authentication requires NEXUS_GITHUB_TOKEN (set in environment or Windows "
            "Credential Manager via `uv run nexus keys set NEXUS_GITHUB_TOKEN`); fallback to "
            "gh auth token, GH_TOKEN, GITHUB_TOKEN, clone tokens, or read tokens is disabled"
        ),
        use_keyring=use_keyring,
        keyring_get=keyring_get,
    )
