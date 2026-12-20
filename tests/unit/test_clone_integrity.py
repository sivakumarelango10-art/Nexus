"""Regression tests for clone dirty-state safety, Windows CRLF/racy-git, and repo isolation."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus.github.auth import AuthMode, GitHubCredential
from nexus.workspace import clones


def _git_exe() -> str:
    exe = shutil.which("git")
    assert exe is not None, "git executable is required"
    return exe


def _run_git(args: list[str], *, env: dict[str, str] | None = None) -> None:
    subprocess.check_call(  # noqa: S603 - resolved local git binary with static test args
        [_git_exe(), *args],
        env=env,
    )


def _make_clone_cred() -> GitHubCredential:
    return GitHubCredential(
        mode=AuthMode.ENV_TOKEN,
        _token="ghp_test_clone_token_not_real",
        purpose="clone",
    )


def _init_lf_remote_and_crlf_clone(base: Path) -> tuple[Path, Path]:
    origin = base / "origin"
    work = base / "ws" / "repositories" / "owner__crlf-app"
    sys_cfg = base / "system_gitconfig"
    origin.mkdir(parents=True)
    work.parent.mkdir(parents=True, exist_ok=True)
    sys_cfg.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")

    # Initialize remote with LF blobs (autocrlf=false).
    init_env = os.environ.copy()
    init_env["GIT_CONFIG_NOSYSTEM"] = "1"
    init_env["GIT_TERMINAL_PROMPT"] = "0"
    _run_git(["init", "-b", "main", "-q", str(origin)], env=init_env)
    (origin / "README.md").write_bytes(b"line1\nline2\nline3\n")
    (origin / "app.py").write_bytes(b"def ok() -> int:\n    return 1\n")
    _run_git(
        ["-C", str(origin), "-c", "core.autocrlf=false", "add", "README.md", "app.py"],
        env=init_env,
    )
    _run_git(
        [
            "-C",
            str(origin),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        env=init_env,
    )

    # Clone using a system gitconfig setting core.autocrlf=true (mirrors Git for Windows
    # C:\Program Files\Git\etc\gitconfig so local .git/config does NOT contain core.autocrlf).
    clone_env = os.environ.copy()
    clone_env.pop("GIT_CONFIG_NOSYSTEM", None)
    clone_env["GIT_CONFIG_SYSTEM"] = str(sys_cfg)
    clone_env["GIT_TERMINAL_PROMPT"] = "0"
    _run_git(["clone", "-q", str(origin), str(work)], env=clone_env)
    return origin, work


def test_racy_git_crlf_checkout_is_not_falsely_dirty_with_nosystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces Scan #211 (safeguard): GIT_CONFIG_NOSYSTEM=1 drops core.autocrlf=true."""
    _origin, work = _init_lf_remote_and_crlf_clone(tmp_path)
    time.sleep(1.2)

    # Without allowlisted core.autocrlf, confirm the exact underlying false-dirty repro occurs.
    clones._system_autocrlf.cache_clear()
    monkeypatch.setattr(clones, "_system_autocrlf", lambda: None)
    assert clones.is_dirty(work) is True

    # With allowlisted core.autocrlf="true" (matching Windows system gitconfig), while keeping
    # GIT_CONFIG_NOSYSTEM=1 and GIT_SAFE active, the clean CRLF checkout passes cleanly.
    monkeypatch.setattr(clones, "_system_autocrlf", lambda: "true")
    assert clones.is_dirty(work) is False

    # Genuine content edits MUST still be detected.
    (work / "README.md").write_bytes(b"line1\r\nline2\r\nLOCAL EDIT\r\n")
    assert clones.is_dirty(work) is True
    assert any("README.md" in ln for ln in clones._dirty_lines(work))


def test_ensure_clone_refuses_dirty_repo_with_paths_and_isolates_other_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clones, "_system_autocrlf", lambda: "true")
    monkeypatch.setattr(
        clones.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=20 * 1024**3, used=5 * 1024**3, free=15 * 1024**3),
    )
    ws = tmp_path / "ws"
    _origin_a, work_a = _init_lf_remote_and_crlf_clone(tmp_path / "a")
    target_a = clones.clone_dir(ws, "owner/dirty-a")
    target_a.parent.mkdir(parents=True, exist_ok=True)
    work_a.rename(target_a)

    # Untracked local file must block ensure_clone and name the file.
    (target_a / "notes.tmp").write_text("user notes", encoding="utf-8")
    with pytest.raises(clones.CloneError, match=r"has local changes.*notes\.tmp"):
        clones.ensure_clone(
            ws,
            "owner/dirty-a",
            "main",
            1,
            100,
            credential=_make_clone_cred(),
            clone_base_url="http://127.0.0.1:9",
            retries=0,
        )
    assert (target_a / "notes.tmp").read_text(encoding="utf-8") == "user notes"

    # Tracked staged edit must also block ensure_clone.
    (target_a / "notes.tmp").unlink()
    (target_a / "app.py").write_bytes(b"def ok() -> int:\n    return 2\n")
    _run_git(["-C", str(target_a), "add", "app.py"])
    with pytest.raises(clones.CloneError, match=r"has local changes.*app\.py"):
        clones.ensure_clone(
            ws,
            "owner/dirty-a",
            "main",
            1,
            100,
            credential=_make_clone_cred(),
            clone_base_url="http://127.0.0.1:9",
            retries=0,
        )

    # Independent clean repo B must stay unaffected by dirty repo A.
    _origin_b, work_b = _init_lf_remote_and_crlf_clone(tmp_path / "b")
    target_b = clones.clone_dir(ws, "owner/clean-b")
    work_b.rename(target_b)
    assert clones.is_dirty(target_b) is False
    assert clones.is_dirty(target_a) is True


def test_system_autocrlf_rejects_unlisted_values_and_keeps_git_env_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clones._system_autocrlf.cache_clear()
    captured: dict[str, object] = {}

    def fake_subproc(cmd: list[str], **kw: object) -> SimpleNamespace:
        captured["cmd"] = cmd
        captured["env"] = kw["env"]
        return SimpleNamespace(returncode=0, stdout="malicious-value\n")

    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "C:/evil/gitconfig")
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", "ghp_should_not_leak")
    monkeypatch.setattr(clones.subprocess, "run", fake_subproc)
    assert clones._system_autocrlf() is None
    env = captured["env"]
    assert isinstance(env, dict)
    assert "GIT_CONFIG_SYSTEM" not in env
    assert "NEXUS_GITHUB_TOKEN" not in env
    clones._system_autocrlf.cache_clear()

    def fake_true(_cmd: list[str], **_kw: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="true\n")

    monkeypatch.setattr(clones.subprocess, "run", fake_true)
    args = clones._git_safe_args()
    assert "core.autocrlf=true" in " ".join(args)
    assert "credential.helper=" in " ".join(args)
    assert "core.askPass=" in " ".join(args)
    assert "protocol.file.allow=never" in " ".join(args)
    git_env = clones._git_env()
    assert git_env["GIT_CONFIG_NOSYSTEM"] == "1"
    clones._system_autocrlf.cache_clear()
