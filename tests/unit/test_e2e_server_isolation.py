"""The E2E server must never run against a real NEXUS data directory.

Every "protected" directory here is a fake one under tmp_path; the owner's real directories are
only ever compared as paths, never opened.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from nexus.devtools import e2e_server
from nexus.devtools.e2e_server import E2EIsolationError, isolated_data_dir

STOP_TEXT = "stopped by owner"
Layout = dict[str, Path]


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    """A fake OS temp root next to fake production and development checkouts with STOP active."""
    dirs = {"temp": tmp_path / "os-temp", "prod": tmp_path / "Nexus" / "data",
            "dev": tmp_path / "Nexus-E2E" / "data"}
    for path in dirs.values():
        path.mkdir(parents=True)
    for name in ("prod", "dev"):
        (dirs[name] / "STOP").write_text(STOP_TEXT, encoding="utf-8")
    monkeypatch.setattr(e2e_server.tempfile, "gettempdir", lambda: str(dirs["temp"]))
    monkeypatch.setattr(e2e_server, "protected_roots",
                        lambda: (dirs["prod"].parent, dirs["dev"].parent))
    return dirs


def _snapshot(layout: Layout) -> dict[str, tuple[bytes, int]]:
    root = layout["temp"].parent
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file()
            else (b"", 0) for p in root.rglob("*")}


def _link_dir(link: Path, target: Path) -> None:
    """A junction on Windows (needs no privilege), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> list[str]:
    """Run main() with the database and server replaced by recorders."""
    calls: list[str] = []

    class FakeDatabase:
        def __init__(self, url: str) -> None:
            calls.append(url)

        def create_all(self) -> None:
            calls.append("create_all")

    monkeypatch.setattr(e2e_server, "Database", FakeDatabase)
    monkeypatch.setattr(e2e_server, "seed", lambda *_: calls.append("seed"))
    monkeypatch.setattr(e2e_server, "fake_updater", lambda *_: None)
    monkeypatch.setattr(e2e_server, "create_app", lambda *_, **__: calls.append("app"))
    monkeypatch.setattr(e2e_server.uvicorn, "run", lambda *_, **__: calls.append("serve"))
    # main() replaces this function for its own process; restore it after the test.
    from nexus.orchestrator import conditions

    monkeypatch.setattr(conditions, "recovery_conditions", conditions.recovery_conditions)
    monkeypatch.setattr(sys, "argv", ["e2e_server", *argv])
    try:
        e2e_server.main()
    except SystemExit as exc:
        calls.append(f"exit {exc.code}")
    return calls


def test_default_directory_is_a_new_one_inside_temp(layout: Layout) -> None:
    data_dir = isolated_data_dir()
    assert data_dir.parent == layout["temp"].resolve()
    assert data_dir.is_dir()
    assert not any(data_dir.iterdir())


@pytest.mark.parametrize("exists", [True, False])
def test_custom_directory_inside_temp_is_accepted(layout: Layout, exists: bool) -> None:
    custom = layout["temp"] / "nested" / "run"
    if exists:
        custom.mkdir(parents=True)
    assert isolated_data_dir(str(custom)) == custom.resolve()
    assert custom.exists() is exists  # validation itself creates nothing


@pytest.mark.parametrize("name", ["prod", "dev"])
@pytest.mark.parametrize("suffix", ["", "nested", ".."])
def test_real_data_directories_are_rejected(layout: Layout, name: str, suffix: str) -> None:
    target = layout[name].parent if suffix == ".." else layout[name] / suffix
    with pytest.raises(E2EIsolationError, match="protected"):
        isolated_data_dir(str(target))


@pytest.mark.parametrize("name", ["prod", "dev"])
def test_real_data_directory_is_rejected_even_inside_temp(
        layout: Layout, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The protected list holds on its own, not only through the temp-root rule."""
    monkeypatch.setattr(e2e_server.tempfile, "gettempdir", lambda: str(layout["temp"].parent))
    with pytest.raises(E2EIsolationError, match="protected"):
        isolated_data_dir(str(layout[name]))
    with pytest.raises(E2EIsolationError, match="protected"):  # an ancestor of a checkout
        monkeypatch.setattr(e2e_server, "protected_roots", lambda: (layout[name],))
        isolated_data_dir(str(layout[name].parent))


def test_owner_checkouts_are_protected() -> None:
    roots = e2e_server.protected_roots()
    assert Path("F:/Nexus") in roots
    assert Path("F:/Nexus-E2E") in roots
    assert e2e_server.PROJECT_ROOT in roots


def test_configured_data_directory_is_protected(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = tmp_path / "configured"
    monkeypatch.setenv("NEXUS_DATA_DIR", str(configured))
    with pytest.raises(E2EIsolationError, match="protected"):
        isolated_data_dir(str(configured))


@pytest.mark.parametrize("raw", [r"F:\Nexus\data", r"F:\Nexus-E2E\data"])
def test_owner_paths_are_rejected(raw: str) -> None:
    with pytest.raises(E2EIsolationError):
        isolated_data_dir(raw)


def test_paths_outside_temp_are_rejected(layout: Layout) -> None:
    for outside in (layout["temp"].parent / "elsewhere", layout["temp"],
                    layout["temp"].parent / "os-temp-sibling"):
        with pytest.raises(E2EIsolationError, match="not inside the temporary"):
            isolated_data_dir(str(outside))


def test_empty_argument_is_not_treated_as_the_default(
        layout: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(layout["prod"])
    with pytest.raises(E2EIsolationError, match="protected"):
        isolated_data_dir("")


@pytest.mark.parametrize("tail", ["../Nexus/data", "run/../../Nexus-E2E/data", "run/../other"])
def test_path_traversal_is_rejected(layout: Layout, tail: str) -> None:
    with pytest.raises(E2EIsolationError, match="traversal"):
        isolated_data_dir(f"{layout['temp']}/{tail}")


@pytest.mark.parametrize("name", ["prod", "dev"])
@pytest.mark.parametrize("child", ["", "new"])
def test_junction_or_symlink_escape_is_rejected(layout: Layout, name: str, child: str) -> None:
    link = layout["temp"] / "innocent"
    _link_dir(link, layout[name])
    with pytest.raises(E2EIsolationError, match="protected"):
        isolated_data_dir(str(link / child))


def test_link_to_an_unprotected_outside_directory_is_rejected(layout: Layout) -> None:
    outside = layout["temp"].parent / "elsewhere"
    outside.mkdir()
    _link_dir(layout["temp"] / "innocent", outside)
    with pytest.raises(E2EIsolationError, match="not inside the temporary"):
        isolated_data_dir(str(layout["temp"] / "innocent"))


def test_directory_holding_a_hard_linked_stop_is_rejected(layout: Layout) -> None:
    """Path resolution cannot see hard links, so existing content is refused."""
    custom = layout["temp"] / "run"
    custom.mkdir()
    os.link(layout["prod"] / "STOP", custom / "STOP")
    with pytest.raises(E2EIsolationError, match="new or empty"):
        isolated_data_dir(str(custom))


def test_temp_variable_pointing_into_a_checkout_is_rejected(
        layout: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2e_server.tempfile, "gettempdir", lambda: str(layout["prod"]))
    before = _snapshot(layout)
    with pytest.raises(E2EIsolationError, match="temporary directory"):
        isolated_data_dir()
    assert _snapshot(layout) == before


def test_rejection_happens_before_database_and_leaves_stop_untouched(
        layout: Layout, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    _link_dir(layout["temp"] / "innocent", layout["prod"])
    before = _snapshot(layout)
    for bad in (layout["prod"], layout["dev"], layout["temp"] / "innocent",
                f"{layout['temp']}/../Nexus/data", layout["temp"].parent / "elsewhere"):
        assert _run_main(monkeypatch, "--data-dir", str(bad)) == ["exit 2"]
        assert "E2E isolation not guaranteed" in capsys.readouterr().err
    assert _snapshot(layout) == before
    assert (layout["prod"] / "STOP").read_text(encoding="utf-8") == STOP_TEXT


def test_accepted_directory_reaches_the_server(
        layout: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = layout["temp"] / "run"
    calls = _run_main(monkeypatch, "--data-dir", str(custom))
    assert calls[0] == f"sqlite:///{(custom.resolve() / 'database' / 'nexus.db').as_posix()}"
    assert calls[1:] == ["create_all", "seed", "app", "serve"]


def test_real_process_exits_with_a_clear_error(tmp_path: Path) -> None:
    """End to end, with a fake checkout supplied through the environment."""
    fake = tmp_path / "fake-production"
    fake.mkdir()
    (fake / "STOP").write_text(STOP_TEXT, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "nexus.devtools.e2e_server", "--port", "0",
         "--data-dir", str(fake)],
        env={**os.environ, "NEXUS_DATA_DIR": str(fake)}, capture_output=True, text=True,
        timeout=60, check=False)
    assert result.returncode == 2
    assert "E2E isolation not guaranteed" in result.stderr
    assert [p.name for p in fake.iterdir()] == ["STOP"]
    assert (fake / "STOP").read_text(encoding="utf-8") == STOP_TEXT
