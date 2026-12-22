"""The database file is taken from the parsed URL, so escaped characters cannot misplace it."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import make_url

from nexus.db.session import Database, _sqlite_path


def test_an_escaped_url_creates_no_stray_folder(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "data dir" / "nexus.db"
    rendered = make_url(f"sqlite:///{target.as_posix()}").render_as_string(hide_password=False)
    escaped = rendered.replace("C:/", "C%3A/")
    db = Database(escaped)
    db.create_all()
    db.engine.dispose()
    assert _sqlite_path(escaped) == target
    assert target.is_file()
    assert [p.name for p in tmp_path.iterdir()] == ["data dir"]


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "postgresql://h/db"])
def test_only_sqlite_files_have_a_path(url: str) -> None:
    assert _sqlite_path(url) is None
