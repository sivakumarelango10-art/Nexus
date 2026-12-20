"""Tests for scoped, ephemeral private-repository git clone/fetch authentication."""

from __future__ import annotations

import base64
import io
import logging
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus import cli
from nexus.api.app import create_app, default_client_factory
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.models import AuditLog
from nexus.db.session import Database
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import PYTHON_IMAGE, DockerSandbox
from nexus.github.auth import (
    AuthMode,
    CredentialError,
    GitHubCredential,
    resolve_clone_credential,
    resolve_credential,
    resolve_read_credential,
)
from nexus.github.writer import GitHubWriter
from nexus.orchestrator.worker import Services
from nexus.redaction import MASK, RedactingFilter
from nexus.repair import service as repair_service
from nexus.workspace import clones
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_repair import patch_env, reader_for, settings_for, writer_for
from tests.unit.test_safe_contribution_pipeline import _prepare_proposed

_GIT_BIN = shutil.which("git") or "git"


def _git_local(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(  # noqa: S603
        [_GIT_BIN, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


class _PrivateGitServer:
    """In-memory loopback smart-HTTP Git server enforcing Basic token auth (zero network)."""

    def __init__(self, tmp_path: Path, expected_token: str) -> None:
        self.work = tmp_path / "upstream_work"
        self.bare = tmp_path / "upstream_bare.git"
        _git_local(["init", "-b", "main", str(self.work)], tmp_path)
        _git_local(["config", "user.name", "NEXUS Test"], self.work)
        _git_local(["config", "user.email", "nexus-test@example.com"], self.work)
        (self.work / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git_local(["add", "."], self.work)
        _git_local(["commit", "-m", "initial"], self.work)
        _git_local(["clone", "--bare", str(self.work), str(self.bare)], tmp_path)

        self.expected_header = "Basic " + base64.b64encode(
            f"x-access-token:{expected_token}".encode()
        ).decode("ascii")
        self.requests: list[tuple[str, str, bool]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _authorized(self) -> bool:
                hdr = self.headers.get("Authorization")
                ok = hdr == outer.expected_header
                outer.requests.append((self.command, self.path, ok))
                if not ok:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="GitHub"')
                    self.end_headers()
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._authorized():
                    return
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path.endswith("/info/refs") and qs.get("service") == ["git-upload-pack"]:
                    proc = subprocess.run(  # noqa: S603
                        [_GIT_BIN, "upload-pack", "--stateless-rpc", "--advertise-refs",
                         str(outer.bare)],
                        capture_output=True, check=True,
                    )
                    svc = b"# service=git-upload-pack\n"
                    pkt = f"{len(svc) + 4:04x}".encode("ascii") + svc + b"0000" + proc.stdout
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
                    self.send_header("Content-Length", str(len(pkt)))
                    self.end_headers()
                    self.wfile.write(pkt)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length)
                proc = subprocess.run(  # noqa: S603
                    [_GIT_BIN, "upload-pack", "--stateless-rpc", str(outer.bare)],
                    input=body, capture_output=True, check=True,
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-upload-pack-result")
                self.send_header("Content-Length", str(len(proc.stdout)))
                self.end_headers()
                self.wfile.write(proc.stdout)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = format, args
                return

        self._srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def push_commit(self, text: str) -> str:
        (self.work / "app.py").write_text(text, encoding="utf-8")
        _git_local(["commit", "-am", "update"], self.work)
        _git_local(["fetch", str(self.work), "main:main"], self.bare)
        return _git_local(["rev-parse", "HEAD"], self.work)

    def head(self) -> str:
        return _git_local(["rev-parse", "HEAD"], self.work)

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=2.0)


def _clear_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
        "GIT_ASKPASS", "SSH_ASKPASS", "_NEXUS_GIT_CLONE_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)


def test_successful_private_repo_authentication_clone_and_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_PrivCloneAuthTestToken1234567890"
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", secret)
    monkeypatch.setenv("TMP", str(tmp_path / "sys_tmp"))
    monkeypatch.setenv("TEMP", str(tmp_path / "sys_tmp"))
    (tmp_path / "sys_tmp").mkdir()

    seen_askpass_dirs: list[Path] = []
    seen_cli_args: list[tuple[str, ...]] = []
    orig_run = clones.run

    def spy_run(args: list[str], **kwargs: Any) -> ProcessResult:
        seen_cli_args.append(tuple(args))
        env = kwargs.get("env") or {}
        askpass_path = env.get("GIT_ASKPASS")
        if askpass_path:
            p = Path(askpass_path)
            assert p.exists()
            for child in p.parent.iterdir():
                assert secret not in child.read_text(encoding="utf-8", errors="ignore")
            seen_askpass_dirs.append(p.parent)
        else:
            assert "_NEXUS_GIT_CLONE_TOKEN" not in env
        return orig_run(args, **kwargs)

    monkeypatch.setattr(clones, "run", spy_run)

    srv = _PrivateGitServer(tmp_path, secret)
    try:
        ws = tmp_path / "workspace"
        res1 = clones.ensure_clone(
            ws, f"{OWNER}/priv-repo", "main", 1, 100, min_free_gb=0.0,
            clone_base_url=srv.base_url,
        )
        assert res1.action == "cloned"
        assert res1.head_sha == srv.head()
        assert (res1.path / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        new_head = srv.push_commit("VALUE = 2\n")
        res2 = clones.ensure_clone(
            ws, f"{OWNER}/priv-repo", "main", 1, 100, min_free_gb=0.0,
            clone_base_url=srv.base_url,
        )
        assert res2.action == "updated"
        assert res2.head_sha == new_head
        assert (res2.path / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"

        res3 = clones.ensure_clone(
            ws, f"{OWNER}/priv-repo", "main", 1, 100, min_free_gb=0.0,
            clone_base_url=srv.base_url,
        )
        assert res3.action == "unchanged"

        git_cfg = (res3.path / ".git" / "config").read_text(encoding="utf-8")
        assert secret not in git_cfg
        assert "x-access-token" not in git_cfg
        for cli in seen_cli_args:
            assert secret not in " ".join(cli)
            assert "credential.helper=" in cli and "core.askPass=" in cli

        assert any(ok is False for _, _, ok in srv.requests)
        assert any(ok is True for _, _, ok in srv.requests)
        assert len(seen_askpass_dirs) == 3
        for d in seen_askpass_dirs:
            assert not d.exists()
    finally:
        srv.close()


def test_private_repo_authentication_failure_redacts_token_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server_secret = "ghp_ServerExpectedSecret1234567890"
    wrong_secret = "ghp_ClientRejectedSecret1234567890"
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("TMP", str(tmp_path / "sys_tmp"))
    monkeypatch.setenv("TEMP", str(tmp_path / "sys_tmp"))
    (tmp_path / "sys_tmp").mkdir()

    srv = _PrivateGitServer(tmp_path, server_secret)
    try:
        ws = tmp_path / "workspace"
        with pytest.raises(clones.CloneError, match="authentication failed") as exc_info:
            clones.ensure_clone(
                ws, f"{OWNER}/priv-auth-fail", "main", 1, 100, min_free_gb=0.0,
                credential=GitHubCredential(AuthMode.ENV_TOKEN, wrong_secret, purpose="clone"),
                clone_base_url=srv.base_url,
            )
        msg = str(exc_info.value)
        assert wrong_secret not in msg and server_secret not in msg
        assert list((tmp_path / "sys_tmp").glob("nexus-askpass-*")) == []
    finally:
        srv.close()


def test_private_repo_missing_credentials_and_unsupported_modes_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_gh(*_a: Any, **_k: Any) -> str:
        raise AssertionError("gh auth token must never be invoked for clone/fetch")

    _clear_git_env(monkeypatch)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", fail_gh)

    srv = _PrivateGitServer(tmp_path, "ghp_ServerSecretOnly1234567890ab")
    try:
        ws = tmp_path / "workspace"
        # Missing NEXUS_GITHUB_CLONE_TOKEN fails closed even when write/read tokens exist
        monkeypatch.setenv("NEXUS_GITHUB_TOKEN", "ghp_WriteTokenShouldNotClone123456789")
        monkeypatch.setenv("GH_TOKEN", "ghp_GhTokenShouldNotClone1234567890123")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_GithubTokenShouldNotClone12345678")
        monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", "ghp_ReadTokenShouldNotClone1234567890")
        with pytest.raises(clones.CloneError, match="NEXUS_GITHUB_CLONE_TOKEN"):
            clones.ensure_clone(
                ws, f"{OWNER}/priv-no-creds", "main", 1, 100, min_free_gb=0.0,
                auth_mode="auto", clone_base_url=srv.base_url,
            )

        # Unsupported auth modes fail closed even with NEXUS_GITHUB_CLONE_TOKEN configured
        monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", "ghp_CloneTokenPresent123456789012")
        for bad_mode in ("gh_cli", "anonymous", "github_app", "invalid"):
            with pytest.raises(clones.CloneError, match=r"(unsupported clone|not implemented yet)"):
                clones.ensure_clone(
                    ws, f"{OWNER}/priv-{bad_mode}", "main", 1, 100, min_free_gb=0.0,
                    auth_mode=bad_mode, clone_base_url=srv.base_url,
                )

        # Direct credential overrides using gh_cli or anonymous are also refused
        for bad_cred in (
            GitHubCredential(AuthMode.GH_CLI, "gho_BroadOAuthShouldNotClone1234567890"),
            GitHubCredential(AuthMode.ANONYMOUS),
        ):
            with pytest.raises(clones.CloneError, match="prohibited"):
                clones.ensure_clone(
                    ws, f"{OWNER}/priv-direct-bad", "main", 1, 100, min_free_gb=0.0,
                    credential=bad_cred, clone_base_url=srv.base_url,
                )
        assert srv.requests == []
    finally:
        srv.close()


def test_token_redaction_in_logs_and_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for secret, is_prefixed in (
        ("github_pat_AbCdEf0123456789_SecretCloneTokenValue", True),
        ("opaque-custom-secret!%20value", False),
    ):
        b64 = base64.b64encode(f"x-access-token:{secret}".encode()).decode("ascii")
        quoted = quote(secret, safe="")
        leaked_stderr = (
            f"fatal: remote error header Authorization: Basic {b64} "
            f"https://x-access-token:{secret}@github.com/o/r.git?q={quoted}"
        )

        def fake_run(
            args: list[str], *, _err: str = leaked_stderr, **_kw: Any
        ) -> ProcessResult:
            return ProcessResult(tuple(args), 128, "", _err)

        monkeypatch.setattr(clones, "run", fake_run)

        log_buf = io.StringIO()
        handler = logging.StreamHandler(log_buf)
        handler.addFilter(RedactingFilter())
        test_log = logging.getLogger("nexus.test_clone_redaction")
        test_log.setLevel(logging.ERROR)
        test_log.addHandler(handler)
        try:
            cred = GitHubCredential(AuthMode.ENV_TOKEN, secret, purpose="clone")
            with (
                clones._clone_askpass_env(cred, "https://github.com") as (env, sec),  # noqa: SLF001
                pytest.raises(clones.CloneError) as exc_info,
            ):
                clones.git(
                    "clone", "https://github.com/o/r.git", str(tmp_path / "dst"),
                    _auth_env=env, _secret=sec,
                )
            err_msg = str(exc_info.value)
            test_log.error("clone failed: %s", err_msg)
            if is_prefixed:
                test_log.error("raw leaked pattern: %s", leaked_stderr)
            logged = log_buf.getvalue()
            for candidate in (err_msg, logged):
                assert secret not in candidate
                assert quoted not in candidate
                assert b64 not in candidate
                assert secret not in repr(cred)
                assert secret not in str(cred)
            assert MASK in err_msg and MASK in logged
        finally:
            test_log.removeHandler(handler)


def test_askpass_host_check_and_cleanup_after_subprocess_failure_or_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "ghp_CrashCleanupSecret1234567890"
    monkeypatch.setenv("TMP", str(tmp_path / "sys_tmp"))
    monkeypatch.setenv("TEMP", str(tmp_path / "sys_tmp"))
    (tmp_path / "sys_tmp").mkdir()

    cred = GitHubCredential(AuthMode.ENV_TOKEN, secret, purpose="clone")
    with clones._clone_askpass_env(cred, "https://github.com") as (env, _sec):  # noqa: SLF001
        askpass = Path(env["GIT_ASKPASS"])
        assert askpass.exists()
        ok_user = subprocess.run(  # noqa: S603
            [str(askpass), "Username for 'https://github.com': "],
            env=env, capture_output=True, text=True, check=False,
        )
        ok_pass = subprocess.run(  # noqa: S603
            [str(askpass), "Password for 'https://x-access-token@github.com': "],
            env=env, capture_output=True, text=True, check=False,
        )
        bad_host = subprocess.run(  # noqa: S603
            [str(askpass), "Password for 'https://evil.example': "],
            env=env, capture_output=True, text=True, check=False,
        )
        bad_scheme = subprocess.run(  # noqa: S603
            [str(askpass), "Password for 'http://github.com': "],
            env=env, capture_output=True, text=True, check=False,
        )
        assert ok_user.returncode == 0 and ok_user.stdout.strip() == "x-access-token"
        assert ok_pass.returncode == 0 and ok_pass.stdout.strip() == secret
        assert bad_host.returncode != 0 and secret not in bad_host.stdout
        assert bad_scheme.returncode != 0 and secret not in bad_scheme.stdout
        helper_dir = askpass.parent
    assert not helper_dir.exists()
    assert "_NEXUS_GIT_CLONE_TOKEN" not in os.environ

    captured_dirs: list[Path] = []
    for err in (ProcessResult(("git",), 128, "", "fatal: boom"), KeyboardInterrupt("sigint")):
        def failing_run(
            args: list[str], *, _err: ProcessResult | BaseException = err, **kwargs: Any
        ) -> ProcessResult:
            env_map = kwargs.get("env") or {}
            captured_dirs.append(Path(env_map["GIT_ASKPASS"]).parent)
            if isinstance(_err, BaseException):
                raise _err
            return _err

        monkeypatch.setattr(clones, "run", failing_run)
        if isinstance(err, BaseException):
            with pytest.raises(KeyboardInterrupt):
                clones.ensure_clone(
                    tmp_path / "ws_err", f"{OWNER}/repo", "main", 1, 100, min_free_gb=0.0,
                    credential=cred,
                )
        else:
            with pytest.raises(clones.CloneError):
                clones.ensure_clone(
                    tmp_path / "ws_err", f"{OWNER}/repo", "main", 1, 100, min_free_gb=0.0,
                    credential=cred,
                )
        assert captured_dirs and not captured_dirs[-1].exists()
    assert list((tmp_path / "sys_tmp").glob("nexus-askpass-*")) == []


def test_docker_verification_does_not_receive_github_or_clone_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_clone = "ghp_DockerLeakTestClone1234567890"
    secret_read = "ghp_DockerLeakTestRead12345678901"
    secret_write = "ghp_DockerLeakTestWrite1234567890"
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", secret_clone)
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", secret_read)
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", secret_write)
    monkeypatch.setenv("GITHUB_TOKEN", secret_write)
    monkeypatch.setenv("GH_TOKEN", secret_write)
    monkeypatch.setenv("GIT_ASKPASS", "C:/nonexistent/askpass.cmd")
    monkeypatch.setenv("SSH_ASKPASS", "C:/nonexistent/ssh-askpass.cmd")
    monkeypatch.setenv("_NEXUS_GIT_CLONE_TOKEN", secret_clone)
    monkeypatch.setenv("_NEXUS_GIT_CLONE_HOST", "github.com")
    monkeypatch.setenv("_NEXUS_GIT_CLONE_SCHEME", "https")

    captured_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def spy_runner(args: list[str], **kwargs: Any) -> ProcessResult:
        captured_calls.append((list(args), kwargs.get("env")))
        if args[1:3] == ["volume", "inspect"]:
            return ProcessResult(tuple(args), 1, "", "missing")
        if args[1:3] == ["volume", "ls"]:
            return ProcessResult(tuple(args), 0, "nexus-work-dead\n", "")
        if "du" in args:
            return ProcessResult(tuple(args), 0, "42\t/cache\n", "")
        return ProcessResult(tuple(args), 0, "ok", "")

    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")

    box = DockerSandbox(runner=spy_runner)
    assert box.available() is True
    vol = box.prepare(repo_dir, PYTHON_IMAGE)
    box.run_step(
        vol,
        "pytest:.",
        PYTHON_IMAGE,
        "pytest -q",
        network=False,
        env={
            "GITHUB_TOKEN": secret_write,
            "NEXUS_GITHUB_READ_TOKEN": secret_read,
            "NEXUS_GITHUB_CLONE_TOKEN": secret_clone,
            "_NEXUS_GIT_CLONE_TOKEN": secret_clone,
            "GIT_ASKPASS": "/tmp/bad",
            "SAFE_VAR": "1",
        },
    )
    box.ensure_owned_volume("nexus-cache-pip-v1", PYTHON_IMAGE)
    assert box.volume_size_mb("nexus-cache-pip-v1", PYTHON_IMAGE) == 0.0
    box.cleanup_orphans()
    box.destroy(vol)

    assert len(captured_calls) >= 8
    forbidden_keys = (
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
        "GIT_ASKPASS", "SSH_ASKPASS",
        "_NEXUS_GIT_CLONE_TOKEN", "_NEXUS_GIT_CLONE_HOST", "_NEXUS_GIT_CLONE_SCHEME",
    )
    for args, host_env in captured_calls:
        joined = " ".join(args)
        assert secret_clone not in joined
        assert secret_read not in joined
        assert secret_write not in joined
        assert "GIT_ASKPASS" not in joined
        assert "_NEXUS_GIT_CLONE_TOKEN" not in joined
        assert "NEXUS_GITHUB_READ_TOKEN" not in joined
        assert host_env is not None, f"Docker call missing sanitized host env: {args}"
        for forbidden in forbidden_keys:
            assert forbidden not in host_env
    step_args = next(a for a, _ in captured_calls if "pytest -q" in a)
    assert "SAFE_VAR=1" in step_args
    assert any("rm -rf /work/.git" in " ".join(a) for a, _ in captured_calls)


def test_git_subprocess_env_strips_all_github_and_read_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", "ghp_GitEnvCloneSecret1234567890")
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", "ghp_GitEnvReadSecret12345678901")
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", "ghp_GitEnvWriteSecret1234567890")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_GitEnvGithubSecret123456789")
    monkeypatch.setenv("GH_TOKEN", "ghp_GitEnvGhSecret1234567890123")
    monkeypatch.setenv("GIT_ASKPASS", "/tmp/evil-askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/tmp/evil-ssh-askpass")
    monkeypatch.setenv("_NEXUS_GIT_CLONE_TOKEN", "ghp_GitEnvEphemeral12345678901")

    assert "NEXUS_GITHUB_READ_TOKEN" in clones._STRIPPED_GIT_ENV  # noqa: SLF001
    git_env = clones._git_env()  # noqa: SLF001
    for forbidden in (
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
        "GIT_ASKPASS", "SSH_ASKPASS", "_NEXUS_GIT_CLONE_TOKEN",
    ):
        assert forbidden not in git_env

    captured: list[dict[str, str]] = []

    def spy_run(args: list[str], **kwargs: Any) -> ProcessResult:
        captured.append(dict(kwargs.get("env") or {}))
        return ProcessResult(tuple(args), 0, "main", "")

    monkeypatch.setattr(clones, "run", spy_run)
    assert clones.git("rev-parse", "HEAD", cwd=tmp_path) == "main"
    assert len(captured) == 1
    for forbidden in (
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
        "GIT_ASKPASS", "SSH_ASKPASS", "_NEXUS_GIT_CLONE_TOKEN",
    ):
        assert forbidden not in captured[0]

    # Passing explicit _auth_env on non-clone/fetch commands is rejected fail-closed before run()
    called_with_auth = False

    def fail_if_called(args: list[str], **_kwargs: Any) -> ProcessResult:
        nonlocal called_with_auth
        called_with_auth = True
        return ProcessResult(tuple(args), 0, "", "")

    monkeypatch.setattr(clones, "run", fail_if_called)
    explicit_auth = {
        "nexus_github_clone_token": "tok1",
        "NeXuS_GiThUb_ReAd_ToKeN": "tok2",
        "Git_AskPass": "/tmp/a",
        "SAFE": "1",
    }
    for subcmd in ("rev-parse", "status", "checkout", "diff", "log", "show"):
        with pytest.raises(clones.CloneError, match="only for clone/fetch"):
            clones.git(subcmd, cwd=tmp_path, _auth_env=explicit_auth, _secret="tok1")
    assert called_with_auth is False

    # Defense-in-depth on non-clone/fetch path: even if _git_env() returned mixed/lowercase
    # credential keys, clones.git() strips all of them case-insensitively before invoking run().
    monkeypatch.setattr(
        clones,
        "_git_env",
        lambda: {
            "nexus_github_clone_token": "tok1",
            "NeXuS_GiThUb_ReAd_ToKeN": "tok2",
            "github_token": "tok3",
            "gh_token": "tok4",
            "_nexus_git_clone_token": "tok5",
            "Git_AskPass": "/tmp/a",
            "Ssh_AskPass": "/tmp/s",
            "git_config_global": "/tmp/cfg",
            "safe_keep": "ok",
        },
    )
    captured_mixed: list[dict[str, str]] = []

    def spy_mixed(args: list[str], **kwargs: Any) -> ProcessResult:
        captured_mixed.append(dict(kwargs.get("env") or {}))
        return ProcessResult(tuple(args), 0, "clean", "")

    monkeypatch.setattr(clones, "run", spy_mixed)
    assert clones.git("status", cwd=tmp_path) == "clean"
    assert len(captured_mixed) == 1
    assert captured_mixed[0] == {"safe_keep": "ok"}


@pytest.mark.anyio
async def test_clone_authentication_cannot_authorize_push_pr_merge_or_create(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_secret = "github_pat_ReadOnlyCloneSecret_0123456789"
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", clone_secret)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", lambda *_a: None)

    # 1. Dedicated clone token resolves for clone/fetch ONLY, never for metadata read or writer
    clone_cred = resolve_clone_credential("auto", os.environ)
    with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
        resolve_read_credential("auto", os.environ)
    write_cred = resolve_credential("auto", os.environ)
    assert clone_cred.authenticated is True
    assert write_cred.authenticated is False
    assert write_cred.mode is AuthMode.ANONYMOUS

    settings = settings_for(tmp_path)  # BRANCH_PUSH_ENABLED=false, WRITE_ALLOWLIST=()
    sv = Services(settings, db)
    try:
        with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
            await sv.reader()
        with pytest.raises(CredentialError, match="NEXUS_GITHUB_TOKEN"):
            await sv.writer()
    finally:
        await sv.aclose()

    policy = WritePolicy(settings, db)
    with pytest.raises(PolicyViolation, match="authenticated GitHub credential"):
        GitHubWriter(write_cred, policy, db)

    # 2. clones.git refuses push and refuses attaching askpass env to non-clone/fetch commands
    with pytest.raises(clones.CloneError, match="prohibited"):
        clones.git("push", "origin", "main")
    with (
        clones._clone_askpass_env(clone_cred, "https://github.com") as (env, sec),  # noqa: SLF001
        pytest.raises(clones.CloneError, match="only for clone/fetch"),
    ):
        clones.git("checkout", "main", _auth_env=env, _secret=sec)

    # 3. Even with a writer holding another credential, policy still blocks writes
    remote = FakeRemote()
    head = remote.add_repo(f"{OWNER}/app-one", {"calc.py": "print(1)\n"})
    patch_env(monkeypatch, tmp_path, head)
    job_id, _diff_hash, _fid = await _prepare_proposed(
        tmp_path, db, monkeypatch, remote, settings=settings
    )
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="NEXUS_BRANCH_PUSH_ENABLED=false"):
            await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
        with pytest.raises(PolicyViolation, match="writing to the default branch is prohibited"):
            await w.commit_files(f"{OWNER}/app-one", "main", "main", head, {"a": "b"}, "x")
        with pytest.raises(PolicyViolation, match="open_pr"):
            policy.check_operation("open_pr", f"{OWNER}/app-one", head)
        with pytest.raises(PolicyViolation, match="merge"):
            policy.check_operation("merge", f"{OWNER}/app-one", head)
        with pytest.raises(PolicyViolation, match="requires an atomically claimed approval"):
            await w.create_private_repository("unauthorized-repo", "desc")
    assert remote.writes() == []


@pytest.mark.anyio
async def test_metadata_reads_reject_gh_cli_fallback_and_clone_token(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_gh(*_a: Any, **_k: Any) -> str:
        raise AssertionError("gh auth token must never be invoked for metadata reads")

    _clear_git_env(monkeypatch)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", fail_gh)
    clone_secret = "github_pat_CloneOnlyMustNotReadMeta_012345"
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", clone_secret)
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", "ghp_GeneralTokenNotExplicitReadOnly_12345")
    monkeypatch.setenv("GH_TOKEN", "ghp_GhEnvTokenNotExplicitReadOnly_1234567")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_GithubEnvNotExplicitReadOnly_12345678")

    settings = settings_for(tmp_path, NEXUS_API_TOKEN="api-tok")
    monkeypatch.setenv("NEXUS_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEXUS_DATABASE_URL", settings.database_url)

    # Services.reader(), cli._client(), default_client_factory() all fail closed without READ token
    sv = Services(settings, db)
    try:
        with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
            await sv.reader()
    finally:
        await sv.aclose()

    with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
        cli._client(settings)  # noqa: SLF001
    with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
        default_client_factory(settings)

    # Unsupported modes reject even if NEXUS_GITHUB_READ_TOKEN IS configured
    read_secret = "github_pat_ReadOnlyMetadataToken_0123456789"
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", read_secret)
    for bad_mode in ("gh_cli", "anonymous", "github_app"):
        bad_settings = settings_for(tmp_path, GITHUB_AUTH_MODE=bad_mode)
        bad_sv = Services(bad_settings, db)
        try:
            with pytest.raises(CredentialError):
                await bad_sv.reader()
        finally:
            await bad_sv.aclose()
        with pytest.raises(CredentialError):
            cli._client(bad_settings)  # noqa: SLF001
        with pytest.raises(CredentialError):
            default_client_factory(bad_settings)

    # Explicit NEXUS_GITHUB_READ_TOKEN succeeds cleanly in Services.reader(), CLI, and API factory
    sv_ok = Services(settings, db)
    try:
        reader = await sv_ok.reader()
        assert reader.credential.secret_value() == read_secret
        assert reader.credential.secret_value() != clone_secret
    finally:
        await sv_ok.aclose()

    cli_client = cli._client(settings)  # noqa: SLF001
    try:
        assert cli_client.credential.secret_value() == read_secret
    finally:
        await cli_client.aclose()

    api_client = default_client_factory(settings)
    try:
        assert api_client.credential.secret_value() == read_secret
    finally:
        await api_client.aclose()

    # And neither NEXUS_GITHUB_CLONE_TOKEN nor NEXUS_GITHUB_READ_TOKEN can authenticate GitHubWriter
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", clone_secret)
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", read_secret)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", lambda *_a: None)
    sv_no_write = Services(settings, db)
    try:
        with pytest.raises(CredentialError, match="NEXUS_GITHUB_TOKEN"):
            await sv_no_write.writer()
    finally:
        await sv_no_write.aclose()


def test_cli_and_api_metadata_discovery_fail_closed_without_read_token(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_gh(*_a: Any, **_k: Any) -> str:
        raise AssertionError("gh auth token must never be invoked for metadata reads")

    _clear_git_env(monkeypatch)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", fail_gh)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", "github_pat_CloneTokenCannotDiscover123456")
    monkeypatch.setenv("GH_TOKEN", "ghp_BroadGhTokenMustNotReadMeta123456789")

    settings = settings_for(tmp_path, NEXUS_API_TOKEN="api-tok")
    monkeypatch.setenv("NEXUS_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEXUS_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("NEXUS_API_TOKEN", "api-tok")

    assert cli.main(["discover", "--no-enrich"]) == 4
    assert cli.main(["status"]) == 4

    app = create_app(settings, db, health_interval_s=0)
    with TestClient(app) as http:
        resp_disc = http.post("/api/discovery/runs", headers={"X-Nexus-Token": "api-tok"})
        assert resp_disc.status_code == 503
        assert "NEXUS_GITHUB_READ_TOKEN" in resp_disc.json()["detail"]

        resp_test = http.post(
            "/api/integrations/github/test", headers={"X-Nexus-Token": "api-tok"}
        )
        assert resp_test.status_code == 200
        body = resp_test.json()
        assert body["ok"] is False
        assert "NEXUS_GITHUB_READ_TOKEN" in body["error"]
    with db.session() as s:
        logged = s.scalars(
            select(AuditLog.details).where(AuditLog.action == "integration.test")
        ).one()
        assert logged["ok"] is False
