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

from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.session import Database
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import PYTHON_IMAGE, DockerSandbox
from nexus.github.auth import (
    AuthMode,
    GitHubCredential,
    resolve_clone_credential,
    resolve_credential,
)
from nexus.github.writer import GitHubWriter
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
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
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
                credential=GitHubCredential(AuthMode.ENV_TOKEN, wrong_secret),
                clone_base_url=srv.base_url,
            )
        msg = str(exc_info.value)
        assert wrong_secret not in msg and server_secret not in msg
        assert list((tmp_path / "sys_tmp").glob("nexus-askpass-*")) == []
    finally:
        srv.close()


def test_private_repo_missing_credentials_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_git_env(monkeypatch)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", lambda *_a: None)

    srv = _PrivateGitServer(tmp_path, "ghp_ServerSecretOnly1234567890ab")
    try:
        ws = tmp_path / "workspace"
        with pytest.raises(clones.CloneError, match="authentication required"):
            clones.ensure_clone(
                ws, f"{OWNER}/priv-no-creds", "main", 1, 100, min_free_gb=0.0,
                auth_mode="auto", clone_base_url=srv.base_url,
            )
        with pytest.raises(clones.CloneError, match="gh auth login"):
            clones.ensure_clone(
                ws, f"{OWNER}/priv-gh-cli", "main", 1, 100, min_free_gb=0.0,
                auth_mode="gh_cli", clone_base_url=srv.base_url,
            )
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
            cred = GitHubCredential(AuthMode.ENV_TOKEN, secret)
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

    cred = GitHubCredential(AuthMode.ENV_TOKEN, secret)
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
    secret_write = "ghp_DockerLeakTestWrite1234567890"
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", secret_clone)
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", secret_write)
    monkeypatch.setenv("GITHUB_TOKEN", secret_write)
    monkeypatch.setenv("GH_TOKEN", secret_write)
    monkeypatch.setenv("GIT_ASKPASS", "C:/nonexistent/askpass.cmd")
    monkeypatch.setenv("_NEXUS_GIT_CLONE_TOKEN", secret_clone)

    captured_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def spy_runner(args: list[str], **kwargs: Any) -> ProcessResult:
        captured_calls.append((list(args), kwargs.get("env")))
        return ProcessResult(tuple(args), 0, "ok", "")

    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")

    box = DockerSandbox(runner=spy_runner)
    vol = box.prepare(repo_dir, PYTHON_IMAGE)
    box.run_step(
        vol,
        "pytest:.",
        PYTHON_IMAGE,
        "pytest -q",
        network=False,
        env={
            "GITHUB_TOKEN": secret_write,
            "NEXUS_GITHUB_CLONE_TOKEN": secret_clone,
            "_NEXUS_GIT_CLONE_TOKEN": secret_clone,
            "GIT_ASKPASS": "/tmp/bad",
            "SAFE_VAR": "1",
        },
    )

    assert len(captured_calls) >= 2
    for args, host_env in captured_calls:
        joined = " ".join(args)
        assert secret_clone not in joined
        assert secret_write not in joined
        assert "GIT_ASKPASS" not in joined
        assert "_NEXUS_GIT_CLONE_TOKEN" not in joined
        if host_env is not None:
            for forbidden in (
                "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN",
                "GH_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "_NEXUS_GIT_CLONE_TOKEN",
            ):
                assert forbidden not in host_env
    step_args, _ = captured_calls[-1]
    assert "SAFE_VAR=1" in step_args
    assert any("rm -rf /work/.git" in " ".join(a) for a, _ in captured_calls)


@pytest.mark.anyio
async def test_clone_authentication_cannot_authorize_push_pr_merge_or_create(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_secret = "github_pat_ReadOnlyCloneSecret_0123456789"
    _clear_git_env(monkeypatch)
    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", clone_secret)
    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", lambda *_a: None)

    # 1. Dedicated clone token resolves for clone/fetch ONLY, never for GitHubWriter
    clone_cred = resolve_clone_credential("auto", os.environ)
    write_cred = resolve_credential("auto", os.environ)
    assert clone_cred.authenticated is True
    assert write_cred.authenticated is False
    assert write_cred.mode is AuthMode.ANONYMOUS

    settings = settings_for(tmp_path)  # BRANCH_PUSH_ENABLED=false, WRITE_ALLOWLIST=()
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
