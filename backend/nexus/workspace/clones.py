"""Managed repository clones under ``workspace/repositories/<owner>__<name>``.

Rules: size-checked before cloning, shallow history, never touches a dirty working tree, no
submodules, no local file protocol, and clones are only ever *read* by scanners (scans run on a
copy inside a Docker volume). Writes happen in separate per-job worktrees (``workspace/jobs``).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from nexus.execution.process import run

CLONE_DEPTH = 50
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")

# Hardened git options: hooks pointed at a directory that never exists (so neither repository
# nor global hooks run), no file:// transport, no submodules, no automatic gc surprises.
NO_HOOKS_DIR = (Path.home() / ".nexus-no-hooks-dir").as_posix()
GIT_SAFE = (
    "-c", f"core.hooksPath={NO_HOOKS_DIR}",
    "-c", "protocol.file.allow=never",
    "-c", "submodule.recurse=false",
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
    action: str  # cloned | updated | unchanged


def clone_dir(workspace: Path, full_name: str) -> Path:
    if not _SAFE_NAME.match(full_name) or ".." in full_name:
        raise CloneError(f"refusing unsafe repository name {full_name!r}")
    owner, name = full_name.split("/", 1)
    return workspace / "repositories" / f"{owner}__{name}"


def git(*args: str, cwd: Path | None = None, timeout_s: float = 300) -> str:
    result = run(["git", *GIT_SAFE, *args], cwd=cwd, timeout_s=timeout_s)
    if not result.ok:
        raise CloneError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[:400]}")
    return result.stdout.strip()


def is_dirty(path: Path) -> bool:
    return bool(git("status", "--porcelain", cwd=path))


def ensure_clone(
    workspace: Path,
    full_name: str,
    default_branch: str,
    size_kb: int,
    max_size_mb: int,
    min_free_gb: float = 5.0,
) -> CloneResult:
    """Clone or fast-forward the managed copy of ``full_name`` (read-only usage)."""
    if size_kb / 1024 > max_size_mb:
        raise CloneError(f"{full_name} is {size_kb / 1024:.0f} MB > limit {max_size_mb} MB")
    target = clone_dir(workspace, full_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(target.parent).free / 1024**3
    if free_gb < min_free_gb:
        raise CloneError(f"only {free_gb:.1f} GB free; need {min_free_gb} GB to clone")

    url = f"https://github.com/{full_name}.git"
    if not (target / ".git").exists():
        git("clone", "--depth", str(CLONE_DEPTH), "--single-branch", "--branch", default_branch,
            "--no-recurse-submodules", url, str(target), timeout_s=900)
        return CloneResult(full_name, target, git("rev-parse", "HEAD", cwd=target), "cloned")

    if is_dirty(target):
        raise CloneError(f"{target} has local changes; NEXUS never overwrites them")
    before = git("rev-parse", "HEAD", cwd=target)
    git("fetch", "--depth", str(CLONE_DEPTH), "origin", default_branch, cwd=target, timeout_s=600)
    git("checkout", "--detach", "FETCH_HEAD", cwd=target)
    after = git("rev-parse", "HEAD", cwd=target)
    return CloneResult(full_name, target, after, "unchanged" if after == before else "updated")
