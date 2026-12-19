import subprocess

import pytest

from nexus.github.auth import (
    AuthMode,
    CredentialError,
    resolve_clone_credential,
    resolve_credential,
    resolve_read_credential,
    strip_github_credential_env,
)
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


def test_resolve_credential_rejects_unknown_mode() -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"runner must not be called: {args}")

    with pytest.raises(CredentialError, match="unsupported"):
        resolve_credential("bogus", {"GH_TOKEN": FAKE_TOKEN}, fail_runner)


def test_resolve_credential_ignores_clone_and_read_only_tokens() -> None:
    cred = resolve_credential(
        "auto",
        {
            "NEXUS_GITHUB_CLONE_TOKEN": FAKE_TOKEN,
            "NEXUS_GITHUB_READ_TOKEN": FAKE_TOKEN,
        },
        runner_returning(1, ""),
    )
    assert cred.mode is AuthMode.ANONYMOUS
    assert not cred.authenticated


def test_resolve_clone_credential_accepts_only_clone_token_in_auto_mode() -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for clone: {args}")

    cred = resolve_clone_credential(
        "auto",
        {"NEXUS_GITHUB_CLONE_TOKEN": f"  {FAKE_TOKEN}  "},
        fail_runner,
    )
    assert cred.mode is AuthMode.ENV_TOKEN
    assert cred.authenticated
    assert cred.secret_value() == FAKE_TOKEN


@pytest.mark.parametrize("env_map", [
    {},
    {"NEXUS_GITHUB_CLONE_TOKEN": "   "},
    {"NEXUS_GITHUB_TOKEN": FAKE_TOKEN, "GH_TOKEN": FAKE_TOKEN, "GITHUB_TOKEN": FAKE_TOKEN},
    {"NEXUS_GITHUB_READ_TOKEN": FAKE_TOKEN},
])
def test_resolve_clone_credential_fails_closed_without_clone_token(
    env_map: dict[str, str],
) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for clone: {args}")

    with pytest.raises(CredentialError, match="NEXUS_GITHUB_CLONE_TOKEN"):
        resolve_clone_credential("auto", env_map, fail_runner)


@pytest.mark.parametrize("bad_mode", ["gh_cli", "anonymous", "github_app", "unknown", ""])
def test_resolve_clone_credential_rejects_unsupported_modes_and_never_calls_gh(
    bad_mode: str,
) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for clone: {args}")

    with pytest.raises(CredentialError):
        resolve_clone_credential(
            bad_mode,
            {"NEXUS_GITHUB_CLONE_TOKEN": FAKE_TOKEN, "GH_TOKEN": FAKE_TOKEN},
            fail_runner,
        )


def test_resolve_read_credential_accepts_only_explicit_read_token() -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for metadata reads: {args}")

    cred = resolve_read_credential(
        "auto",
        {"NEXUS_GITHUB_READ_TOKEN": f"  {FAKE_TOKEN}  "},
        fail_runner,
    )
    assert cred.mode is AuthMode.ENV_TOKEN
    assert cred.authenticated
    assert cred.headers() == {"Authorization": f"Bearer {FAKE_TOKEN}"}


@pytest.mark.parametrize("env_map", [
    {},
    {"NEXUS_GITHUB_READ_TOKEN": "  \t "},
    {"NEXUS_GITHUB_CLONE_TOKEN": FAKE_TOKEN},
    {"NEXUS_GITHUB_TOKEN": FAKE_TOKEN, "GH_TOKEN": FAKE_TOKEN, "GITHUB_TOKEN": FAKE_TOKEN},
])
def test_resolve_read_credential_fails_closed_and_ignores_clone_or_write_tokens(
    env_map: dict[str, str],
) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for metadata reads: {args}")

    with pytest.raises(CredentialError, match="NEXUS_GITHUB_READ_TOKEN"):
        resolve_read_credential("auto", env_map, fail_runner)


@pytest.mark.parametrize("bad_mode", ["gh_cli", "anonymous", "github_app", "unknown", ""])
def test_resolve_read_credential_rejects_unsupported_modes(bad_mode: str) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for metadata reads: {args}")

    with pytest.raises(CredentialError):
        resolve_read_credential(
            bad_mode,
            {"NEXUS_GITHUB_READ_TOKEN": FAKE_TOKEN, "GH_TOKEN": FAKE_TOKEN},
            fail_runner,
        )


def test_strip_github_credential_env_handles_lowercase_and_mixed_case() -> None:
    raw = {
        "nexus_github_clone_token": "tok1",
        "NeXuS_GiThUb_ReAd_ToKeN": "tok2",
        "nexus_github_token": "tok3",
        "Github_Token": "tok4",
        "gh_token": "tok5",
        "_nexus_git_clone_token": "tok6",
        "_Nexus_Git_Clone_Host": "github.com",
        "_nexus_git_clone_scheme": "https",
        "git_askpass": "/tmp/askpass",
        "Ssh_AskPass": "/tmp/ssh-askpass",
        "git_config_parameters": "evil=1",
        "SystemRoot": r"C:\Windows",
        "custom_lower": "kept",
        "NEXUS_TOAST_TITLE": "alert",
    }
    cleaned = strip_github_credential_env(raw, extra_blocked=("GIT_CONFIG_PARAMETERS",))
    assert cleaned == {
        "SystemRoot": r"C:\Windows",
        "custom_lower": "kept",
        "NEXUS_TOAST_TITLE": "alert",
    }
    assert "nexus_github_clone_token" in raw  # input mapping is never mutated
