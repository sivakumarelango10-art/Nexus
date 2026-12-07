"""Secret-finding evidence and human false-positive management."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.db.models import AuditLog, Repository, ScanFinding
from nexus.intelligence import scan_service
from nexus.intelligence.findings import Finding
from nexus.intelligence.secrets_scan import classify, path_context, scan_secrets
from nexus.intelligence.triage import TriageError, triage_finding
from tests.unit.test_phase2_scanning import _empty_repo_db

PEM_HEAD = "-----BEGIN " + "RSA PRIVATE KEY-----"  # split so scanners skip this file
BODY = "MIIEowIBAAKCAQEA" + "q7Bz9Xk3" * 6


@pytest.mark.parametrize(("path", "context"), [
    ("tests/unit/test_redaction.py", "test"), ("apps/api/test/guard.spec.ts", "test"),
    ("src/a.test.tsx", "test"), ("conftest.py", "test"), ("docs/AUDIT.md", "docs"),
    ("README.md", "docs"), (".github/workflows/ci.yml", "ci"), ("docker-compose.yml", "ci"),
    (".env.example", "example"), ("src/server/db.ts", "source"), ("prisma/seed.ts", "source"),
])
def test_path_context(path: str, context: str) -> None:
    assert path_context(path) == context


def test_private_key_header_without_material_is_only_a_smell() -> None:
    confidence, evidence = classify("private-key", PEM_HEAD, "docs/AUDIT.md", ["- JWT tokens"])
    assert confidence == "smell" and "no key material" in evidence


def test_private_key_with_material_in_source_is_confirmed() -> None:
    assert classify("private-key", PEM_HEAD, "src/keys.py", [BODY])[0] == "confirmed"
    assert classify("private-key", PEM_HEAD, "tests/k.py", [BODY])[0] == "probable"


def test_database_urls_local_vs_remote() -> None:
    local = "postgres://app:s3cretpw@localhost:5432/app"
    remote = "postgres://app:s3cretpw@db.prod-cluster.example.net:5432/app"
    assert classify("postgres-url-with-password", local, "src/db.ts", [])[0] == "smell"
    assert classify("postgres-url-with-password", remote, "src/db.ts", [])[0] == "confirmed"
    assert classify("postgres-url-with-password", remote, ".github/workflows/ci.yml",
                    [])[0] == "probable"


def test_token_in_a_test_file_is_reported_but_not_confirmed(tmp_path: Path) -> None:
    token = "ghp_" + "A1b2C3d4E5" * 4
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(f'T = "{token}"\n', encoding="utf-8")
    (tmp_path / "app.py").write_text(f'T = "{token}"\n', encoding="utf-8")
    found = {f.path: f for f in scan_secrets(tmp_path)}
    assert found["tests/test_x.py"].confidence == "probable"
    assert found["app.py"].confidence == "confirmed"
    assert token not in repr(found)
    # evidence never changes the fingerprint, so re-classification does not reopen findings
    a, b = found["app.py"], found["tests/test_x.py"]
    assert Finding(a.tool, a.rule, a.severity, "smell", a.category, a.message, a.path,
                   evidence="other", discriminator=a.discriminator).fingerprint == a.fingerprint
    assert a.fingerprint != b.fingerprint


LEAK = Finding("nexus-secrets", "github-token", "critical", "confirmed", "secret",
               "possible github token (value not shown)", "src/a.py", 3, "token in source")


def _scan_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
               findings: list[Finding]) -> tuple[Any, Any]:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="abc", path=tmp_path))
    monkeypatch.setattr(scan_service, "analyze_tree",
                        lambda *_a, **_k: scan_service.Analysis(findings, [], {}))
    return settings, db


def test_false_positive_is_kept_carried_forward_and_unscored(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _scan_with(tmp_path, monkeypatch, [LEAK])
    first = scan_service.scan_repository(settings, db, "o/blank")
    assert first.health_score == 75 and first.result == "findings"
    with db.session() as s:
        row = s.scalars(select(ScanFinding)).one()
        assert row.evidence == "token in source"
        finding_id = row.id

    with pytest.raises(TriageError):
        triage_finding(db, finding_id, "false_positive", "")  # a reason is required
    done = triage_finding(db, finding_id, "false_positive", "rotated test fixture, not live")
    assert done["health"] == 100
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None and repo.health_score == 100

    second = scan_service.scan_repository(settings, db, "o/blank")
    assert second.health_score == 100 and second.result == "clean"
    assert scan_service.open_findings(db, "o/blank") == []
    with db.session() as s:
        statuses = [f.status for f in s.scalars(select(ScanFinding).order_by(ScanFinding.id))]
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert statuses == ["false_positive", "false_positive"]  # recorded, never deleted
    assert "finding.false_positive" in actions

    triage_finding(db, finding_id, "open", "")  # reopening needs no reason
    third = scan_service.scan_repository(settings, db, "o/blank")
    assert third.health_score == 75 and len(scan_service.open_findings(db, "o/blank")) == 1


def test_fixed_findings_cannot_be_triaged(tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _scan_with(tmp_path, monkeypatch, [LEAK])
    scan_service.scan_repository(settings, db, "o/blank")
    with db.session() as s:
        row = s.scalars(select(ScanFinding)).one()
        row.status = "fixed"
        finding_id = row.id
    with pytest.raises(TriageError, match="fixed"):
        triage_finding(db, finding_id, "accepted_risk", "already fixed upstream")
    with pytest.raises(TriageError, match="does not exist"):
        triage_finding(db, 999, "accepted_risk", "no such finding")


def test_triage_endpoint_needs_the_token(tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_repair import settings_for

    _s, db = _scan_with(tmp_path, monkeypatch, [LEAK])
    settings = settings_for(tmp_path, NEXUS_API_TOKEN="tok-triage")
    scan_service.scan_repository(settings, db, "o/blank")
    with db.session() as s:
        finding_id = s.scalars(select(ScanFinding.id)).one()
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        body = {"status": "accepted_risk", "reason": "internal demo key, revoked"}
        assert http.post(f"/api/findings/{finding_id}/triage", json=body).status_code == 401
        bad = http.post(f"/api/findings/{finding_id}/triage", json={"status": "deleted"},
                        headers={"X-Nexus-Token": "tok-triage"})
        assert bad.status_code == 400
        ok = http.post(f"/api/findings/{finding_id}/triage", json=body,
                       headers={"X-Nexus-Token": "tok-triage"})
        assert ok.status_code == 200 and ok.json()["status"] == "accepted_risk"
        missing = http.post("/api/findings/999/triage", json=body,
                            headers={"X-Nexus-Token": "tok-triage"})
        assert missing.status_code == 404
