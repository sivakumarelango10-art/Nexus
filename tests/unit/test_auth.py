import subprocess

import pytest

from nexus.github.auth import AuthMode, CredentialError, resolve_credential
from tests.conftest import FAKE_TOKEN


def runner_returning(code: int, out: str):  # type: ignore[no-untyped-def]
    def run(args: list[str]) -> subprocess.CompletedProcess[str]:
        assert args[1:3] == ["auth", "token"]
        return subprocess.CompletedProcess(args, code, stdout=out, stderr="")
    return run


def test_env_token_wins_in_auto_mode() -> None:
    cred = resolve_credential("auto", {"GH_TOKEN": FAKE_TOKEN}, runner_returning(0, "other"))
    assert cred.mode is AuthMode.ENV_TOKEN
    assert cred.headers() == {"Authorization": f"Bearer {FAKE_TOKEN}"}


def test_gh_cli_used_when_no_env_token() -> None:
    cred = resolve_credential("auto", {}, runner_returning(0, f"{FAKE_TOKEN}\n"))
    assert cred.mode is AuthMode.GH_CLI
    assert cred.authenticated


def test_falls_back_to_anonymous_when_gh_not_logged_in() -> None:
    cred = resolve_credential("auto", {}, runner_returning(1, ""))
    assert cred.mode is AuthMode.ANONYMOUS
    assert cred.headers() == {}


def test_gh_cli_mode_requires_login() -> None:
    with pytest.raises(CredentialError, match="gh auth login"):
        resolve_credential("gh_cli", {}, runner_returning(1, ""))


def test_gh_cli_mode_ignores_env_token() -> None:
    cred = resolve_credential("gh_cli", {"GH_TOKEN": "x"}, runner_returning(0, FAKE_TOKEN))
    assert cred.mode is AuthMode.GH_CLI


def test_github_app_mode_not_yet_available() -> None:
    with pytest.raises(CredentialError, match="Phase 9"):
        resolve_credential("github_app", {})


def test_token_never_in_repr_or_str() -> None:
    cred = resolve_credential("auto", {"GH_TOKEN": FAKE_TOKEN})
    assert FAKE_TOKEN not in repr(cred)
    assert FAKE_TOKEN not in str(cred)
    assert FAKE_TOKEN not in f"{cred}"
