"""Managed repository clones under ``workspace/repositories/<owner>__<name>``.

Rules: size-checked before cloning, shallow history, never touches a dirty working tree, no
submodules, no local file protocol, and clones are only ever *read* by scanners (scans run on a
copy inside a Docker volume). Writes happen in separate per-job worktrees (``workspace/jobs``).
"""

from __future__ import annotations

import base64
import functools
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlparse

from nexus.execution.process import run
from nexus.github.auth import (
    SUBPROCESS_BLOCKED_GITHUB_ENV_VARS,
    AuthMode,
    CredentialError,
    GitHubCredential,
    resolve_clone_credential,
    strip_github_credential_env,
)
from nexus.redaction import MASK, redact

CLONE_DEPTH = 50
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
_ALLOWED_GIT_SUBCOMMANDS = frozenset({
    "clone", "fetch", "checkout", "status", "rev-parse", "diff", "log", "show",
})
_AUTH_GIT_SUBCOMMANDS = frozenset({"clone", "fetch"})
_GIT_CONFIG_STRIPPED_ENV = (
    "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
)
_STRIPPED_GIT_ENV = (
    *sorted(SUBPROCESS_BLOCKED_GITHUB_ENV_VARS),
    *_GIT_CONFIG_STRIPPED_ENV,
)
_STRIPPED_GIT_ENV_UPPER = frozenset(k.upper() for k in _STRIPPED_GIT_ENV)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_AUTOCRLF = frozenset({"true", "false", "input"})
_AUTH_FAILURE_MARKERS = (
    "authentication failed",
    "could not read username",
    "terminal prompts disabled",
    "http basic: access denied",
    "invalid username or token",
    "invalid username or password",
)
_TRANSIENT_GIT_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "could not resolve host",
    "temporary failure in name resolution",
    "early eof",
    "rpc failed",
    "recv failure",
    "send failure",
    "returned error: 502",
    "returned error: 503",
    "returned error: 504",
    "returned error: 500",
    "ssl_error_syscall",
    "schannel",
    "unable to access",
)


def _is_transient_git_error(exc: CloneError) -> bool:
    low = str(exc).lower()
    if any(m in low for m in _AUTH_FAILURE_MARKERS):
        return False
    if "not found in upstream" in low or "repository not found" in low:
        return False
    if "returned error: 401" in low or "returned error: 403" in low or "returned error: 404" in low:
        return False
    return any(m in low for m in _TRANSIENT_GIT_MARKERS)


def _run_git_transient_retry(
    action: Callable[[], str],
    *,
    retries: int = 2,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Retry clone/fetch only on transient transport/5xx errors; never retry auth failures."""
    for attempt in range(retries + 1):
        try:
            return action()
        except CloneError as exc:
            if attempt >= retries or not _is_transient_git_error(exc):
                raise
            sleep(1.5 * (attempt + 1))
    raise CloneError("unreachable")  # pragma: no cover
_ASKPASS_HELPER_PY = """import os
import sys
from urllib.parse import urlparse

prompt = sys.argv[1] if len(sys.argv) > 1 else ""
expected_host = (os.environ.get("_NEXUS_GIT_CLONE_HOST") or "").strip().lower()
expected_scheme = (os.environ.get("_NEXUS_GIT_CLONE_SCHEME") or "").strip().lower()
if not expected_host or not expected_scheme:
    sys.exit(1)

url = ""
parts = prompt.split("'")
if len(parts) >= 2:
    url = parts[1]
parsed = urlparse(url)
if (parsed.scheme or "").lower() != expected_scheme:
    sys.exit(1)
if (parsed.hostname or "").lower() != expected_host:
    sys.exit(1)

low = prompt.lstrip().lower()
if low.startswith("username"):
    sys.stdout.write("x-access-token\\n")
elif low.startswith("password"):
    token = os.environ.get("_NEXUS_GIT_CLONE_TOKEN") or ""
    if not token:
        sys.exit(1)
    sys.stdout.write(token + "\\n")
else:
    sys.exit(1)
"""

# Hardened git options: hooks pointed at a directory that never exists (so neither repository
# nor global hooks run), no file:// transport, no submodules, no credential helpers, no auto gc.
NO_HOOKS_DIR = (Path.home() / ".nexus-no-hooks-dir").as_posix()
GIT_SAFE = (
    "-c", f"core.hooksPath={NO_HOOKS_DIR}",
    "-c", "protocol.file.allow=never",
    "-c", "submodule.recurse=false",
    "-c", "credential.helper=",
    "-c", "core.askPass=",
    "-c", "core.longpaths=true",
    "-c", "gc.auto=0",
)


class CloneError(RuntimeError):
    pass


@dataclass(frozen=True)
class CloneResult:
    full_name: str
    path: Path
    head_sha: str
    action: str  # cloned | updated | unchanged | offline


def clone_dir(workspace: Path, full_name: str) -> Path:
    if not _SAFE_NAME.match(full_name) or ".." in full_name:
        raise CloneError(f"refusing unsafe repository name {full_name!r}")
    owner, name = full_name.split("/", 1)
    return workspace / "repositories" / f"{owner}__{name}"


def clone_exists(workspace: Path, full_name: str) -> bool:
    return (clone_dir(workspace, full_name) / ".git").exists()


def _scrub_secret(text: str, secret: str | None) -> str:
    cleaned = redact(text)
    if secret:
        encoded = quote(secret, safe="")
        b64_basic = base64.b64encode(f"x-access-token:{secret}".encode()).decode("ascii")
        b64_raw = base64.b64encode(secret.encode()).decode("ascii")
        for needle in (b64_basic, b64_raw, encoded, secret):
            if needle:
                cleaned = cleaned.replace(needle, MASK)
    return redact(cleaned)


def _validated_clone_base_url(base_url: str) -> tuple[str, str, str]:
    clean = base_url.strip().rstrip("/")
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password:
        raise CloneError("clone URL must not embed credentials")
    if not host:
        raise CloneError("invalid clone base URL: missing host")
    if scheme == "https" or (scheme == "http" and host in _LOOPBACK_HOSTS):
        return clean, scheme, host
    raise CloneError(f"unsupported clone URL scheme {scheme!r} for host {host!r}")


@functools.lru_cache(maxsize=1)
def _system_autocrlf() -> str | None:
    """Read only the allowlisted ``core.autocrlf`` value from system gitconfig.

    ``GIT_CONFIG_NOSYSTEM=1`` blocks unsafe system hooks, credential helpers, proxies, and
    filters, but on Windows it also hides ``core.autocrlf=true``. Without it, Git re-hashes
    racy-git CRLF checkouts against LF blobs and falsely flags clean clones as dirty.
    """
    git_exe = shutil.which("git")
    if not git_exe:
        return None
    env = strip_github_credential_env(os.environ, extra_blocked=_GIT_CONFIG_STRIPPED_ENV)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    try:
        proc = subprocess.run(  # noqa: S603 - resolved local git binary with static arguments
            [git_exe, "config", "--system", "--get", "core.autocrlf"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip().lower()
    return val if val in _VALID_AUTOCRLF else None


def _git_safe_args() -> tuple[str, ...]:
    autocrlf = _system_autocrlf()
    if autocrlf is not None:
        return (*GIT_SAFE, "-c", f"core.autocrlf={autocrlf}")
    return GIT_SAFE


def _git_env() -> dict[str, str]:
    env = strip_github_credential_env(os.environ, extra_blocked=_GIT_CONFIG_STRIPPED_ENV)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


@contextmanager
def _clone_askpass_env(
    credential: GitHubCredential | None,
    clone_base_url: str,
) -> Iterator[tuple[dict[str, str], str | None]]:
    """Build an ephemeral askpass env strictly for one clone/fetch call, deleting helpers after."""
    if credential is None or not credential.authenticated:
        yield _git_env(), None
        return

    token = credential.secret_value()
    if not token:
        yield _git_env(), None
        return

    _, scheme, host = _validated_clone_base_url(clone_base_url)
    temp_dir = Path(tempfile.mkdtemp(prefix="nexus-askpass-"))
    env = _git_env()
    try:
        if os.name != "nt":
            os.chmod(temp_dir, stat.S_IRWXU)
        helper_py = temp_dir / "helper.py"
        helper_py.write_text(_ASKPASS_HELPER_PY, encoding="utf-8")
        if os.name != "nt":
            os.chmod(helper_py, stat.S_IRUSR | stat.S_IWUSR)

        if os.name == "nt":
            launcher = temp_dir / "askpass.cmd"
            launcher.write_text(
                f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
                f'"{sys.executable}" -I "{helper_py}" "%~1"\r\n',
                encoding="utf-8",
            )
        else:
            launcher = temp_dir / "askpass.sh"
            py_q = sys.executable.replace("'", "'\"'\"'")
            helper_q = str(helper_py).replace("'", "'\"'\"'")
            launcher.write_text(
                f"#!/bin/sh\nexec '{py_q}' -I '{helper_q}' \"$1\"\n",
                encoding="utf-8",
            )
            os.chmod(launcher, stat.S_IRWXU)

        env["GIT_ASKPASS"] = str(launcher)
        env["_NEXUS_GIT_CLONE_TOKEN"] = token
        env["_NEXUS_GIT_CLONE_HOST"] = host
        env["_NEXUS_GIT_CLONE_SCHEME"] = scheme
        yield env, token
    finally:
        env.pop("_NEXUS_GIT_CLONE_TOKEN", None)
        env.pop("GIT_ASKPASS", None)
        shutil.rmtree(temp_dir, ignore_errors=True)


def git(
    *args: str,
    cwd: Path | None = None,
    timeout_s: float = 300,
    _auth_env: Mapping[str, str] | None = None,
    _secret: str | None = None,
) -> str:
    cmd = args[0].strip().lower() if args else ""
    if not cmd or cmd not in _ALLOWED_GIT_SUBCOMMANDS:
        label = args[0] if args else "<empty>"
        raise CloneError(f"git subcommand {label!r} is prohibited; remote writes use GitHubWriter")
    if _auth_env is not None and cmd not in _AUTH_GIT_SUBCOMMANDS:
        raise CloneError(f"clone authentication is permitted only for clone/fetch, not {cmd!r}")

    env = dict(_auth_env) if _auth_env is not None else _git_env()
    if cmd not in _AUTH_GIT_SUBCOMMANDS:
        for key in list(env):
            if key.upper() in _STRIPPED_GIT_ENV_UPPER:
                env.pop(key, None)

    result = run(["git", *_git_safe_args(), *args], cwd=cwd, timeout_s=timeout_s, env=env)
    if not result.ok:
        raw_err = _scrub_secret((result.stderr or result.stdout).strip(), _secret)
        low_err = raw_err.lower()
        if cmd in _AUTH_GIT_SUBCOMMANDS and any(m in low_err for m in _AUTH_FAILURE_MARKERS):
            if _secret:
                raise CloneError(
                    f"git {args[0]} failed: authentication failed for GitHub repository "
                    "(credentials rejected; secret not logged)"
                )
            raise CloneError(
                f"git {args[0]} failed: authentication required; configure "
                "NEXUS_GITHUB_CLONE_TOKEN"
            )
        raise CloneError(f"git {args[0]} failed: {raw_err[:400]}")
    return _scrub_secret(result.stdout.strip(), _secret)


def _dirty_lines(path: Path) -> list[str]:
    raw = git("status", "--porcelain", cwd=path)
    return [line.strip() for line in raw.splitlines() if line.strip()]


def is_dirty(path: Path) -> bool:
    return bool(_dirty_lines(path))


def ensure_clone(
    workspace: Path,
    full_name: str,
    default_branch: str,
    size_kb: int,
    max_size_mb: int,
    min_free_gb: float = 5.0,
    *,
    credential: GitHubCredential | None = None,
    auth_mode: str = "auto",
    clone_base_url: str = "https://github.com",
    retries: int = 2,
    sleep: Callable[[float], None] = time.sleep,
    online: Callable[[], bool] | None = None,
) -> CloneResult:
    """Clone or fast-forward the managed copy of ``full_name`` (read-only usage).

    With `online`, a failed fetch while this PC has no internet returns the existing clean copy
    as it is (action "offline"), so scans and fixes go on locally. Any other failure is raised."""
    if size_kb / 1024 > max_size_mb:
        raise CloneError(f"{full_name} is {size_kb / 1024:.0f} MB > limit {max_size_mb} MB")
    target = clone_dir(workspace, full_name)

    clean_base, _, _ = _validated_clone_base_url(clone_base_url)
    if credential is None:
        try:
            cred = resolve_clone_credential(auth_mode, os.environ)
        except CredentialError as exc:
            raise CloneError(str(exc)) from exc
    else:
        if (
            credential.mode is not AuthMode.ENV_TOKEN
            or not credential.authenticated
            or credential.purpose != "clone"
        ):
            raise CloneError(
                "clone/fetch authentication requires an explicit clone token credential "
                "(gh_cli, anonymous, read, write, and untagged credentials are prohibited)"
            )
        cred = credential

    target.parent.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(target.parent).free / 1024**3
    if free_gb < min_free_gb:
        raise CloneError(f"only {free_gb:.1f} GB free; need {min_free_gb} GB to clone")

    url = f"{clean_base}/{full_name}.git"
    if not (target / ".git").exists():
        def _do_clone() -> str:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            with _clone_askpass_env(cred, clean_base) as (auth_env, secret):
                return git(
                    "clone", "--depth", str(CLONE_DEPTH), "--single-branch",
                    "--branch", default_branch, "--no-recurse-submodules", url, str(target),
                    timeout_s=900, _auth_env=auth_env, _secret=secret,
                )

        _run_git_transient_retry(_do_clone, retries=retries, sleep=sleep)
        return CloneResult(full_name, target, git("rev-parse", "HEAD", cwd=target), "cloned")

    dirty_lines = _dirty_lines(target)
    if dirty_lines:
        preview = ", ".join(dirty_lines[:5])
        more = f" (+{len(dirty_lines) - 5} more)" if len(dirty_lines) > 5 else ""
        raise CloneError(
            f"{target} has local changes; NEXUS never overwrites them ({preview}{more})"
        )
    before = git("rev-parse", "HEAD", cwd=target)

    def _do_fetch() -> str:
        with _clone_askpass_env(cred, clean_base) as (auth_env, secret):
            return git(
                "fetch", "--depth", str(CLONE_DEPTH), "origin", default_branch,
                cwd=target, timeout_s=600, _auth_env=auth_env, _secret=secret,
            )

    try:
        _run_git_transient_retry(_do_fetch, retries=retries, sleep=sleep)
    except CloneError as exc:
        if online is None or not _is_transient_git_error(exc) or online():
            raise
        return CloneResult(full_name, target, before, "offline")
    git("checkout", "--detach", "FETCH_HEAD", cwd=target)
    after = git("rev-parse", "HEAD", cwd=target)
    return CloneResult(full_name, target, after, "unchanged" if after == before else "updated")


def clone_release(full_name: str, branch: str, sha: str, target: Path, *,
                  auth_mode: str = "auto", clone_base_url: str = "https://github.com",
                  min_free_gb: float = 5.0) -> None:
    """A complete, separate copy of one branch, checked out at exactly ``sha`` (the updater's
    staging copy). Full history, because the installation is fast-forwarded from it."""
    clean_base, _, _ = _validated_clone_base_url(clone_base_url)
    if not _SAFE_NAME.match(full_name):
        raise CloneError(f"unsafe repository name {full_name!r}")
    if target.exists():
        raise CloneError(f"{target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(target.parent).free / 1024**3
    if free_gb < min_free_gb:
        raise CloneError(f"only {free_gb:.1f} GB free; need {min_free_gb} GB")
    try:
        cred = resolve_clone_credential(auth_mode, os.environ)
    except CredentialError as exc:
        raise CloneError(str(exc)) from exc
    with _clone_askpass_env(cred, clean_base) as (auth_env, secret):
        git("clone", "--no-tags", "--single-branch", "--branch", branch,
            "--no-recurse-submodules", f"{clean_base}/{full_name}.git", str(target),
            timeout_s=900, _auth_env=auth_env, _secret=secret)
    git("checkout", "--detach", sha, cwd=target)
    if git("rev-parse", "HEAD", cwd=target) != sha:
        raise CloneError(f"the downloaded copy is not at {sha[:9]}")
