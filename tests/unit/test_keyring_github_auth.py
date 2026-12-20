"""Tests for role-specific GitHub credentials stored via Windows Credential Manager."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from keyring.errors import KeyringError, PasswordDeleteError

from nexus import cli
from nexus.ai import keys as keys_mod
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.core.policy.autonomy import AutonomyPolicy
from nexus.db.session import Database
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import DockerSandbox
from nexus.github.auth import (
    AuthMode,
    CredentialError,
    resolve_clone_credential,
    resolve_read_credential,
    resolve_write_credential,
)
from nexus.github.client import GitHubClient, ReadOnlyViolation
from nexus.github.writer import GitHubWriter
from nexus.ops.contribution_report import sanitize_text
from nexus.orchestrator.worker import Services
from nexus.workspace import clones
from tests.conftest import OWNER
from tests.unit.test_repair import settings_for

READ_TOK = "github_pat_KeyringReadOnlyToken_0123456789"
CLONE_TOK = "github_pat_KeyringCloneOnlyToken_012345678"
WRITE_TOK = "ghp_KeyringWriteOnlyTokenValue_01234567890"


def _install_fake_keyring(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """Install an in-memory fake Credential Manager backend scoped to the test."""
    store: dict[tuple[str, str], str] = {}

    def fake_get(service: str, name: str) -> str | None:
        return store.get((service, name))

    def fake_set(service: str, name: str, value: str) -> None:
        store[(service, name)] = value

    def fake_delete(service: str, name: str) -> None:
        if (service, name) not in store:
            raise PasswordDeleteError("missing")
        del store[(service, name)]

    monkeypatch.setattr("keyring.get_password", fake_get)
    monkeypatch.setattr("keyring.set_password", fake_set)
    monkeypatch.setattr("keyring.delete_password", fake_delete)
    return store


def test_keyring_adapter_uses_nexus_ai_service_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _install_fake_keyring(monkeypatch)
    keys_mod.keyring_set("NEXUS_GITHUB_READ_TOKEN", f"  {READ_TOK}  ")
    assert store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] == READ_TOK
    assert keys_mod._keyring_get("NEXUS_GITHUB_READ_TOKEN") == READ_TOK  # noqa: SLF001

    with pytest.raises(ValueError, match="empty value"):
        keys_mod.keyring_set("NEXUS_GITHUB_READ_TOKEN", "   \n ")

    keys_mod.keyring_delete("NEXUS_GITHUB_READ_TOKEN")
    assert (keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN") not in store
    # Deleting absent entries does not raise PasswordDeleteError
    keys_mod.keyring_delete("NEXUS_GITHUB_READ_TOKEN")

    def broken_get(_svc: str, _name: str) -> str | None:
        raise KeyringError("locked vault")

    monkeypatch.setattr("keyring.get_password", broken_get)
    assert keys_mod._keyring_get("NEXUS_GITHUB_READ_TOKEN") is None  # noqa: SLF001


def test_role_tokens_resolve_from_keyring_with_env_precedence_and_purpose_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _install_fake_keyring(monkeypatch)
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] = READ_TOK
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN")] = CLONE_TOK
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = WRITE_TOK

    def fail_gh(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("gh auth token must never be invoked")

    monkeypatch.setattr("nexus.github.auth.token_from_gh_cli", fail_gh)

    r_cred = resolve_read_credential("auto", {}, fail_gh)
    c_cred = resolve_clone_credential("auto", {}, fail_gh)
    w_cred = resolve_write_credential("auto", {}, fail_gh)

    assert r_cred.mode is AuthMode.ENV_TOKEN and r_cred.purpose == "read"
    assert r_cred.secret_value() == READ_TOK
    assert c_cred.mode is AuthMode.ENV_TOKEN and c_cred.purpose == "clone"
    assert c_cred.secret_value() == CLONE_TOK
    assert w_cred.mode is AuthMode.ENV_TOKEN and w_cred.purpose == "write"
    assert w_cred.secret_value() == WRITE_TOK

    # Process environment takes precedence over Credential Manager entries
    env_override_read = "github_pat_EnvReadOverrideToken_012345678"
    r_env = resolve_read_credential("auto", {"NEXUS_GITHUB_READ_TOKEN": env_override_read}, fail_gh)
    assert r_env.secret_value() == env_override_read

    # Cross-purpose client enforcement stays intact
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    try:
        policy = WritePolicy(settings, db)
        with pytest.raises(ReadOnlyViolation):
            GitHubClient(c_cred)
        with pytest.raises(ReadOnlyViolation):
            GitHubClient(w_cred)
        with pytest.raises(PolicyViolation):
            GitHubWriter(r_cred, policy, db)
        with pytest.raises(PolicyViolation):
            GitHubWriter(c_cred, policy, db)
        # Force insufficient disk space to keep test deterministic and verify ordering.
        from types import SimpleNamespace

        monkeypatch.setattr(
            clones.shutil,
            "disk_usage",
            lambda _path: SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=1 * 1024**3),
        )
        with pytest.raises(clones.CloneError, match="clone token credential"):
            clones.ensure_clone(
                tmp_path / "ws", f"{OWNER}/app", "main", 5, 100, credential=r_cred
            )
    finally:
        db.dispose()


def test_cross_purpose_token_reuse_rejected_across_env_and_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _install_fake_keyring(monkeypatch)
    shared = "github_pat_SharedTokenConflictSecret_01234"
    other = "github_pat_DistinctThirdTokenSecret_01234"

    # 1. Both in Credential Manager -> rejected
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] = shared
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN")] = shared
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = other

    with pytest.raises(CredentialError, match="conflicting GitHub credentials") as exc_read:
        resolve_read_credential("auto", {})
    assert shared not in str(exc_read.value)
    with pytest.raises(CredentialError, match="conflicting GitHub credentials"):
        resolve_clone_credential("auto", {})

    # 2. One in Credential Manager, conflicting duplicate in process env -> rejected
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] = shared
    del store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN")]
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = other

    with pytest.raises(CredentialError, match="conflicting GitHub credentials") as exc_env:
        resolve_read_credential("auto", {"NEXUS_GITHUB_CLONE_TOKEN": shared})
    assert shared not in str(exc_env.value)
    with pytest.raises(CredentialError, match="conflicting GitHub credentials"):
        resolve_clone_credential("auto", {"NEXUS_GITHUB_CLONE_TOKEN": shared})

    # 3. Write in keyring matching GH_TOKEN in env -> rejected
    store.clear()
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = shared
    with pytest.raises(CredentialError, match="conflicting GitHub credentials"):
        resolve_write_credential("auto", {"GH_TOKEN": shared})


def test_missing_credentials_fail_closed_with_actionable_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_keyring(monkeypatch)
    monkeypatch.setattr(
        "nexus.github.auth.token_from_gh_cli",
        lambda *_a: (_ for _ in ()).throw(AssertionError("gh auth token must never be invoked")),
    )
    ambient = {"GH_TOKEN": READ_TOK, "GITHUB_TOKEN": CLONE_TOK}

    with pytest.raises(CredentialError, match="nexus keys set NEXUS_GITHUB_READ_TOKEN") as e1:
        resolve_read_credential("auto", ambient)
    assert READ_TOK not in str(e1.value)

    with pytest.raises(CredentialError, match="nexus keys set NEXUS_GITHUB_CLONE_TOKEN") as e2:
        resolve_clone_credential("auto", ambient)
    assert CLONE_TOK not in str(e2.value)

    with pytest.raises(CredentialError, match="nexus keys set NEXUS_GITHUB_TOKEN"):
        resolve_write_credential("auto", ambient)


def test_cli_keys_set_list_delete_for_github_tokens_without_leaking_or_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import getpass

    store = _install_fake_keyring(monkeypatch)
    dotenv = tmp_path / ".env"
    dotenv.write_text("NEXUS_GITHUB_OWNER=test-owner\n", encoding="utf-8")
    monkeypatch.setenv("NEXUS_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEXUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'nexus.db').as_posix()}")

    # Initial list shows all 3 GitHub keys unset without printing secrets
    assert cli.main(["keys", "list"]) == 0
    out_before = capsys.readouterr().out
    assert "NEXUS_GITHUB_READ_TOKEN" in out_before
    assert "NEXUS_GITHUB_CLONE_TOKEN" in out_before
    assert "NEXUS_GITHUB_TOKEN" in out_before
    for tok in (READ_TOK, CLONE_TOK, WRITE_TOK):
        assert tok not in out_before

    # Hidden prompts store each distinct role token into Credential Manager (not .env)
    prompts: list[str] = []
    answers = iter([READ_TOK, CLONE_TOK, READ_TOK, WRITE_TOK])

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    assert cli.main(["keys", "set", "NEXUS_GITHUB_READ_TOKEN"]) == 0
    assert cli.main(["keys", "set", "NEXUS_GITHUB_CLONE_TOKEN"]) == 0
    # Reusing READ_TOK when setting NEXUS_GITHUB_TOKEN is rejected cleanly without echoing it
    assert cli.main(["keys", "set", "NEXUS_GITHUB_TOKEN"]) == 2
    err_reuse = capsys.readouterr().err
    assert "conflicting GitHub credentials" in err_reuse
    assert READ_TOK not in err_reuse
    # Distinct write token succeeds
    assert cli.main(["keys", "set", "NEXUS_GITHUB_TOKEN"]) == 0

    assert all("input hidden" in p for p in prompts)
    assert dotenv.read_text(encoding="utf-8") == "NEXUS_GITHUB_OWNER=test-owner\n"

    # List displays only status/source/role, never any secret material or length
    capsys.readouterr()
    assert cli.main(["keys", "list"]) == 0
    out_after = capsys.readouterr().out
    assert f"{'NEXUS_GITHUB_READ_TOKEN':<26} set (keyring, role=read)" in out_after
    assert f"{'NEXUS_GITHUB_CLONE_TOKEN':<26} set (keyring, role=clone)" in out_after
    assert f"{'NEXUS_GITHUB_TOKEN':<26} set (keyring, role=write)" in out_after
    for tok in (READ_TOK, CLONE_TOK, WRITE_TOK):
        assert tok not in out_after
        assert tok[:8] not in out_after

    # Delete removes entry from Credential Manager
    assert cli.main(["keys", "delete", "NEXUS_GITHUB_CLONE_TOKEN"]) == 0
    assert (keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN") not in store
    capsys.readouterr()
    assert cli.main(["keys", "list"]) == 0
    out_del = capsys.readouterr().out
    assert f"{'NEXUS_GITHUB_CLONE_TOKEN':<26} -" in out_del


def test_keyring_tokens_stay_out_of_child_subprocesses_and_redacted_in_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _install_fake_keyring(monkeypatch)
    opaque_read = "opaque-custom-read-secret-998877"
    opaque_clone = "opaque-custom-clone-secret-665544"
    opaque_write = "opaque-custom-write-secret-332211"
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] = opaque_read
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN")] = opaque_clone
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = opaque_write

    # 1. Reports / sanitize_text mask Credential Manager tokens even without ghp_/github_pat_ prefix
    raw = f"leaked {opaque_read} {opaque_clone} {opaque_write}"
    masked = sanitize_text(raw)
    for sec in (opaque_read, opaque_clone, opaque_write):
        assert sec not in masked
    assert "[REDACTED]" in masked

    # 2. Docker & git non-clone/fetch subprocesses never receive Credential Manager tokens
    docker_envs: list[dict[str, str]] = []

    def fake_docker_run(args: list[str], **kwargs: Any) -> ProcessResult:
        docker_envs.append(dict(kwargs.get("env") or {}))
        return ProcessResult(tuple(args), 0, "ok", "")

    box = DockerSandbox(runner=fake_docker_run)
    box._run_docker(["ps"], timeout_s=5)  # noqa: SLF001
    assert docker_envs
    joined_docker = json.dumps(docker_envs[-1])
    for sec in (opaque_read, opaque_clone, opaque_write):
        assert sec not in joined_docker

    git_envs: list[dict[str, str]] = []

    def spy_git_run(args: list[str], **kwargs: Any) -> ProcessResult:
        git_envs.append(dict(kwargs.get("env") or {}))
        return ProcessResult(tuple(args), 0, "main", "")

    monkeypatch.setattr(clones, "run", spy_git_run)
    clones.git("rev-parse", "HEAD", cwd=tmp_path)
    assert git_envs and not any(
        sec in json.dumps(git_envs[-1]) for sec in (opaque_read, opaque_clone, opaque_write)
    )


def test_scheduled_task_child_process_resolves_keyring_without_dotenv_or_child_leak(
    tmp_path: Path,
) -> None:
    """Spawn a child CLI process using a fake `keyring` module on PYTHONPATH (not WinVault)."""
    fake_pkg = tmp_path / "fake_site"
    (fake_pkg / "keyring").mkdir(parents=True)
    vault_json = tmp_path / "vault.json"
    vault_json.write_text(
        json.dumps(
            {
                "nexus-ai": {
                    "NEXUS_GITHUB_READ_TOKEN": READ_TOK,
                    "NEXUS_GITHUB_CLONE_TOKEN": CLONE_TOK,
                    "NEXUS_GITHUB_TOKEN": WRITE_TOK,
                }
            }
        ),
        encoding="utf-8",
    )
    (fake_pkg / "keyring" / "errors.py").write_text(
        "class KeyringError(Exception):\n    pass\n\n"
        "class PasswordDeleteError(KeyringError):\n    pass\n",
        encoding="utf-8",
    )
    (fake_pkg / "keyring" / "__init__.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from keyring import errors\n"
        "def _load():\n"
        "    return json.loads(Path(os.environ['NEXUS_TEST_VAULT']).read_text(encoding='utf-8'))\n"
        "def get_password(service, username):\n"
        "    return _load().get(service, {}).get(username)\n"
        "def set_password(service, username, password):\n"
        "    raise errors.KeyringError('read-only test stub')\n"
        "def delete_password(service, username):\n"
        "    raise errors.KeyringError('read-only test stub')\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(f"NEXUS_GITHUB_OWNER={OWNER}\n", encoding="utf-8")
    (tmp_path / "data").mkdir()

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("NEXUS_") and k not in ("GH_TOKEN", "GITHUB_TOKEN")
    }
    env["PYTHONPATH"] = os.pathsep.join([str(fake_pkg), str(Path("backend").resolve()), "."])
    env["NEXUS_TEST_VAULT"] = str(vault_json)
    env["NEXUS_ROOT"] = str(tmp_path)
    env["NEXUS_DATA_DIR"] = str(tmp_path / "data")
    env["NEXUS_DATABASE_URL"] = f"sqlite:///{(tmp_path / 'data' / 'nexus.db').as_posix()}"

    # Child CLI `nexus keys list` sees all three role tokens from Credential Manager, not .env
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "nexus.cli", "keys", "list"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"{'NEXUS_GITHUB_READ_TOKEN':<26} set (keyring, role=read)" in proc.stdout
    assert f"{'NEXUS_GITHUB_CLONE_TOKEN':<26} set (keyring, role=clone)" in proc.stdout
    assert f"{'NEXUS_GITHUB_TOKEN':<26} set (keyring, role=write)" in proc.stdout
    for tok in (READ_TOK, CLONE_TOK, WRITE_TOK):
        assert tok not in proc.stdout
        assert tok not in proc.stderr

    # Child worker resolution keeps tokens out of os.environ while opening Services
    probe_code = (
        "import asyncio, os\n"
        "from nexus.config import Settings\n"
        "from nexus.db.session import Database\n"
        "from nexus.orchestrator.worker import Services\n"
        "from nexus.github.auth import resolve_clone_credential, resolve_write_credential\n"
        "s = Settings.load()\n"
        "db = Database(s.database_url)\n"
        "async def run():\n"
        "    sv = Services(s, db)\n"
        "    try:\n"
        "        r = await sv.reader()\n"
        "        assert r.credential.purpose == 'read' and r.credential.secret_value()\n"
        "        c = resolve_clone_credential(s.github_auth_mode, os.environ)\n"
        "        assert c.purpose == 'clone' and c.secret_value()\n"
        "        w = resolve_write_credential(s.github_auth_mode, os.environ)\n"
        "        assert w.purpose == 'write' and w.secret_value()\n"
        "        for k in ('NEXUS_GITHUB_READ_TOKEN', 'NEXUS_GITHUB_CLONE_TOKEN', "
        "'NEXUS_GITHUB_TOKEN'):\n"
        "            assert k not in os.environ\n"
        "    finally:\n"
        "        await sv.aclose()\n"
        "        db.dispose()\n"
        "asyncio.run(run())\n"
    )
    proc2 = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe_code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    dotenv_after = (tmp_path / ".env").read_text(encoding="utf-8")
    assert dotenv_after == f"NEXUS_GITHUB_OWNER={OWNER}\n"
    for tok in (READ_TOK, CLONE_TOK, WRITE_TOK):
        assert tok not in dotenv_after


@pytest.mark.anyio
async def test_services_and_clone_resolve_from_keyring_without_env(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _install_fake_keyring(monkeypatch)
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_READ_TOKEN")] = READ_TOK
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_CLONE_TOKEN")] = CLONE_TOK
    store[(keys_mod.KEYRING_SERVICE, "NEXUS_GITHUB_TOKEN")] = WRITE_TOK
    settings = settings_for(tmp_path)
    AutonomyPolicy(settings, db).set_repository(
        f"{OWNER}/app", "owner", "test keyring services", fields={"mode": 3}
    )

    async def fake_login(self: GitHubWriter) -> str:
        _ = self
        return OWNER

    monkeypatch.setattr(GitHubWriter, "login", fake_login)
    sv = Services(settings, db)
    try:
        reader = await sv.reader()
        assert reader.credential.purpose == "read"
        assert reader.credential.secret_value() == READ_TOK
        writer = await sv.writer()
        assert writer._http.headers.get("Authorization") == f"Bearer {WRITE_TOK}"  # noqa: SLF001
    finally:
        await sv.aclose()

    # ensure_clone resolves NEXUS_GITHUB_CLONE_TOKEN from Credential Manager cleanly
    ws = tmp_path / "ws"
    seen_calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_clone_run(args: list[str], **kwargs: Any) -> ProcessResult:
        env_arg = dict(kwargs.get("env") or {})
        seen_calls.append((list(args), env_arg))
        if "clone" in args:
            (ws / "repositories" / f"{OWNER}__app" / ".git").mkdir(parents=True, exist_ok=True)
            return ProcessResult(tuple(args), 0, "", "")
        if "rev-parse" in args:
            return ProcessResult(tuple(args), 0, "a" * 40, "")
        return ProcessResult(tuple(args), 0, "", "")

    monkeypatch.setattr(clones, "run", fake_clone_run)
    res = clones.ensure_clone(ws, f"{OWNER}/app", "main", 5, 100, min_free_gb=0.0)
    assert res.action == "cloned"
    clone_env = next(e for a, e in seen_calls if "clone" in a)
    rev_env = next(e for a, e in seen_calls if "rev-parse" in a)
    assert clone_env.get("_NEXUS_GIT_CLONE_TOKEN") == CLONE_TOK
    assert "NEXUS_GITHUB_READ_TOKEN" not in clone_env
    assert "NEXUS_GITHUB_TOKEN" not in clone_env
    assert "_NEXUS_GIT_CLONE_TOKEN" not in rev_env
    assert "NEXUS_GITHUB_CLONE_TOKEN" not in rev_env
