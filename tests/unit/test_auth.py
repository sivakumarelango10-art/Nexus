import subprocess
from pathlib import Path

import pytest

from nexus.github.auth import (
    AuthMode,
    CredentialError,
    resolve_clone_credential,
    resolve_credential,
    resolve_read_credential,
    resolve_write_credential,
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


def test_resolve_write_credential_accepts_only_explicit_write_token() -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for writes: {args}")

    write_tok = "ghp_DedicatedWriteTokenValue_01234567890"
    clone_tok = "github_pat_DedicatedCloneTokenValue_0123"
    read_tok = "github_pat_DedicatedReadTokenValue_01234"
    env = {
        "NEXUS_GITHUB_TOKEN": f"  {write_tok}  ",
        "NEXUS_GITHUB_CLONE_TOKEN": clone_tok,
        "NEXUS_GITHUB_READ_TOKEN": read_tok,
        "GH_TOKEN": "ghp_IgnoredGhToken_012345678901234567",
        "GITHUB_TOKEN": "ghp_IgnoredGithubToken_0123456789012",
    }
    cred = resolve_write_credential("auto", env, fail_runner)
    assert cred.mode is AuthMode.ENV_TOKEN
    assert cred.purpose == "write"
    assert cred.authenticated
    assert cred.secret_value() == write_tok
    assert write_tok not in repr(cred)
    assert resolve_read_credential("auto", env, fail_runner).secret_value() == read_tok
    assert resolve_clone_credential("auto", env, fail_runner).secret_value() == clone_tok


@pytest.mark.parametrize("env_map", [
    {},
    {"NEXUS_GITHUB_TOKEN": ""},
    {"NEXUS_GITHUB_TOKEN": "  \t\n "},
    {"GH_TOKEN": FAKE_TOKEN, "GITHUB_TOKEN": FAKE_TOKEN},
    {"NEXUS_GITHUB_CLONE_TOKEN": FAKE_TOKEN, "NEXUS_GITHUB_READ_TOKEN": FAKE_TOKEN},
])
def test_resolve_write_credential_fails_closed_when_missing_or_blank(
    env_map: dict[str, str],
) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for writes: {args}")

    with pytest.raises(CredentialError, match="NEXUS_GITHUB_TOKEN") as exc_info:
        resolve_write_credential("auto", env_map, fail_runner)
    assert FAKE_TOKEN not in str(exc_info.value)


@pytest.mark.parametrize("other_var", [
    "NEXUS_GITHUB_CLONE_TOKEN",
    "NEXUS_GITHUB_READ_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
])
def test_resolve_write_credential_rejects_conflicting_reused_credentials(
    other_var: str,
) -> None:
    shared_tok = "ghp_SharedSecretShouldConflict_012345678"
    with pytest.raises(CredentialError, match="conflicting GitHub credentials") as exc_info:
        resolve_write_credential(
            "auto",
            {"NEXUS_GITHUB_TOKEN": shared_tok, other_var: shared_tok},
        )
    assert shared_tok not in str(exc_info.value)


@pytest.mark.parametrize("bad_mode", ["gh_cli", "anonymous", "github_app", "unknown", ""])
def test_resolve_write_credential_rejects_unsupported_modes(bad_mode: str) -> None:
    def fail_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"gh auth token must never be called for writes: {args}")

    with pytest.raises(CredentialError):
        resolve_write_credential(
            bad_mode,
            {"NEXUS_GITHUB_TOKEN": FAKE_TOKEN, "GH_TOKEN": FAKE_TOKEN},
            fail_runner,
        )


def test_scoped_credentials_reject_cross_boundary_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from nexus.core.policy import PolicyViolation, WritePolicy
    from nexus.db.session import Database
    from nexus.github.auth import GitHubCredential
    from nexus.github.client import GitHubClient, ReadOnlyViolation
    from nexus.github.writer import GitHubWriter
    from nexus.workspace import clones
    from tests.unit.test_repair import settings_for

    # Force low disk space so tests stay host-independent and prove credential checks run first.
    monkeypatch.setattr(
        clones.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=1 * 1024**3),
    )

    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    try:
        policy = WritePolicy(settings, db)
        clone_cred = resolve_clone_credential(
            "auto", {"NEXUS_GITHUB_CLONE_TOKEN": "tok_clone_12345"}
        )
        read_cred = resolve_read_credential("auto", {"NEXUS_GITHUB_READ_TOKEN": "tok_read_123456"})
        write_cred = resolve_write_credential("auto", {"NEXUS_GITHUB_TOKEN": "tok_write_12345"})
        gh_cli_cred = GitHubCredential(AuthMode.GH_CLI, "tok_gh_cli_12345")
        untagged_cred = resolve_credential("auto", {"GH_TOKEN": "tok_legacy_12345"})

        for bad_writer_cred in (clone_cred, read_cred, gh_cli_cred, untagged_cred):
            with pytest.raises(PolicyViolation):
                GitHubWriter(bad_writer_cred, policy, db)

        for bad_reader_cred in (clone_cred, write_cred, gh_cli_cred, untagged_cred):
            with pytest.raises(ReadOnlyViolation):
                GitHubClient(bad_reader_cred)

        ws = tmp_path / "ws"
        for bad_clone_cred in (read_cred, write_cred, gh_cli_cred, untagged_cred):
            with pytest.raises(clones.CloneError, match="clone token credential"):
                clones.ensure_clone(
                    ws,
                    "sivakumarelango10-art/app",
                    "main",
                    10,
                    500,
                    credential=bad_clone_cred,
                )
        assert not (ws / "repositories").exists()

        # Valid clone credentials still enforce the minimum disk-space requirement.
        with pytest.raises(clones.CloneError, match=r"only 1\.0 GB free; need 5\.0 GB to clone"):
            clones.ensure_clone(
                ws,
                "sivakumarelango10-art/app",
                "main",
                10,
                500,
                credential=clone_cred,
            )
    finally:
        db.dispose()


def test_missing_or_conflicting_write_token_prevents_autonomous_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from nexus import cli
    from nexus.core.policy.autonomy import AutonomyPolicy
    from nexus.db.session import Database
    from nexus.ops import daily_commit
    from nexus.orchestrator.worker import Services
    from tests.conftest import OWNER
    from tests.unit.test_repair import settings_for

    for var in (
        "NEXUS_GITHUB_TOKEN",
        "NEXUS_GITHUB_CLONE_TOKEN",
        "NEXUS_GITHUB_READ_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "nexus.github.auth.token_from_gh_cli",
        lambda *_a: (_ for _ in ()).throw(AssertionError("gh auth token must never be invoked")),
    )
    monkeypatch.setenv("GH_TOKEN", "ghp_BroadGhTokenMustNeverPush_1234567890")
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", "github_pat_ReadOnlyMustNotPush_123456789")

    settings = settings_for(tmp_path)
    monkeypatch.setenv("NEXUS_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEXUS_DATABASE_URL", settings.database_url)
    db = Database(settings.database_url)
    db.create_all()
    try:
        async def check_sv() -> None:
            sv = Services(settings, db)
            try:
                with pytest.raises(CredentialError, match="NEXUS_GITHUB_TOKEN"):
                    await sv.writer()
            finally:
                await sv.aclose()

        asyncio.run(check_sv())

        # Mode 2 denies `nexus repair` before resolving write credentials (exit 2)
        assert cli.main(["repair", "clean-app"]) == 2

        # When policy permits repair, missing NEXUS_GITHUB_TOKEN still fails with exit 4
        AutonomyPolicy(settings, db).set_repository(
            f"{OWNER}/clean-app", "owner", "permit repair for credential check", fields={"mode": 3}
        )
        assert cli.main(["repair", "clean-app"]) == 4

        # Autonomous daily commit also fails closed cleanly without GH_TOKEN/gh fallback
        res = asyncio.run(daily_commit.check_daily_commit(db, settings, force=True, test=True))
        assert res["action"] == "error"
        assert "NEXUS_GITHUB_TOKEN" in res["error"]
    finally:
        db.dispose()
