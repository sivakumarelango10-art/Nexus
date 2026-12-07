"""D-14: a false-positive triage of one secret value must not hide another value.

Before D-14 a secret finding's fingerprint was tool|rule|path|message, and the message never
contains the value. Every value matched by the same rule in the same file therefore shared one
fingerprint, and a triage (which applies to all rows with that fingerprint and is carried to
later scans) dismissed a real secret added later next to a test fixture.

``test_a_new_real_secret_next_to_a_dismissed_fixture_stays_open`` drives the real scanner
through ``scan_repository`` and uses no D-14 names, so it also runs on the code before the fix,
where it fails (the second token is reported as false_positive).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from nexus.db.models import ScanFinding
from nexus.intelligence import scan_service
from nexus.intelligence.findings import Finding
from nexus.intelligence.triage import triage_finding
from tests.unit.test_phase2_scanning import _empty_repo_db

# synthetic, split so no scanner matches this file
FIXTURE_TOKEN = "ghp_" + "Fx7Kq2Lm9Z" * 4
REAL_TOKEN = "ghp_" + "Rw3Tn8Vb1C" * 4
CONFIG = "config/deploy.yml"


def _repo(tmp_path: Path, *tokens: str) -> Path:
    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True, exist_ok=True)
    lines = [f"token_{i}: {t}" for i, t in enumerate(tokens)]
    (root / CONFIG).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def _rows(db: object) -> list[ScanFinding]:
    with db.session() as s:  # type: ignore[attr-defined]
        return list(s.scalars(select(ScanFinding).order_by(ScanFinding.id)))


def test_a_new_real_secret_next_to_a_dismissed_fixture_stays_open(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    root = _repo(tmp_path, FIXTURE_TOKEN)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="a1", path=root))

    scan_service.scan_repository(settings, db, "o/blank")
    (fixture_row,) = _rows(db)
    triage_finding(db, fixture_row.id, "false_positive", "synthetic fixture token, not live")

    _repo(tmp_path, FIXTURE_TOKEN, REAL_TOKEN)  # a real secret lands in the same file
    scan_service.scan_repository(settings, db, "o/blank")
    latest = [r for r in _rows(db) if r.scan_id == max(x.scan_id for x in _rows(db))]
    by_line = {r.line: r.status for r in latest}
    assert by_line == {1: "false_positive", 2: "open"}
    assert [f.line for f in scan_service.open_findings(db, "o/blank")] == [2]
    assert all(FIXTURE_TOKEN not in (r.evidence or "") + r.message for r in _rows(db))


def test_secret_fingerprints_are_per_value_and_stable_across_scans(tmp_path: Path) -> None:
    from nexus.intelligence.secrets_scan import load_fingerprint_key, scan_secrets

    root = _repo(tmp_path, FIXTURE_TOKEN, REAL_TOKEN)
    key = load_fingerprint_key(tmp_path / "data")
    assert load_fingerprint_key(tmp_path / "data") == key  # created once, then reused
    first = scan_secrets(root, key=key)
    a, b = first
    assert a.legacy_fingerprint == b.legacy_fingerprint  # the pre-D-14 collision
    assert a.fingerprint != b.fingerprint
    assert [f.fingerprint for f in scan_secrets(root, key=key)] == [a.fingerprint, b.fingerprint]
    # the digest is keyed: another installation's key gives other fingerprints
    other = scan_secrets(root, key=b"k" * 32)
    assert other[0].fingerprint != a.fingerprint
    for f in first:
        assert FIXTURE_TOKEN not in repr(f) and REAL_TOKEN not in repr(f)


def test_findings_without_a_value_keep_their_fingerprint() -> None:
    f = Finding("nexus-secrets", "committed-env-file", "high", "probable", "secret",
                "environment file is committed to the repository", ".env")
    assert f.fingerprint == f.legacy_fingerprint
    lint = Finding("ruff", "F401", "low", "smell", "lint", "unused import", "a.py", 3)
    assert lint.fingerprint == lint.legacy_fingerprint


def _legacy_row(db: object, status: str) -> int:
    """A row as a pre-D-14 scan stored it: fingerprint without the value digest."""
    from nexus.db.models import RepositoryScan

    legacy = Finding("nexus-secrets", "github-token", "critical", "confirmed", "secret",
                     "possible github token (value not shown)", CONFIG, 1).fingerprint
    with db.session() as s:  # type: ignore[attr-defined]
        scan = RepositoryScan(repository_id=7, deep=False, status="succeeded")
        s.add(scan)
        s.flush()
        row = ScanFinding(scan_id=scan.id, repository_id=7, tool="nexus-secrets",
                          rule="github-token", severity="critical", confidence="confirmed",
                          category="secret", message="possible github token (value not shown)",
                          path=CONFIG, line=1, fingerprint=legacy, status=status)
        s.add(row)
        s.flush()
        return row.id


def test_rows_from_before_the_change_keep_history_but_not_a_broad_dismissal(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    root = _repo(tmp_path, FIXTURE_TOKEN, REAL_TOKEN)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="a1", path=root))
    old_id = _legacy_row(db, "false_positive")

    scan_service.scan_repository(settings, db, "o/blank")
    rows = {r.id: r for r in _rows(db)}
    assert rows[old_id].status == "false_positive"  # history is never rewritten
    new = [r for r in rows.values() if r.id != old_id]
    assert [r.status for r in new] == ["open", "open"]  # each value is triaged on its own
    assert all("triage this value on its own" in (r.evidence or "") for r in new)


def test_an_open_row_from_before_the_change_is_not_called_fixed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    root = _repo(tmp_path, FIXTURE_TOKEN)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="a1", path=root))
    old_id = _legacy_row(db, "open")
    with db.session() as s:
        first_seen = s.get(ScanFinding, old_id).first_seen_at  # type: ignore[union-attr]

    scan_service.scan_repository(settings, db, "o/blank")
    rows = {r.id: r for r in _rows(db)}
    assert rows[old_id].status == "open"  # still present: not "fixed"
    (new,) = [r for r in rows.values() if r.id != old_id]
    assert new.status == "open" and new.first_seen_at == first_seen

    (root / CONFIG).write_text("token: removed\n", encoding="utf-8")
    scan_service.scan_repository(settings, db, "o/blank")
    rows = {r.id: r for r in _rows(db)}
    assert rows[old_id].status == "fixed" and rows[new.id].status == "fixed"
