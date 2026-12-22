"""Security and regression tests for hardened POST /api/control/resume (isolated temp paths)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus import audit
from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import AuditLog
from nexus.db.session import Database

API_TOKEN = "test-resume-api-token-0123456789"
PROXY_TOKEN = "test-dashboard-proxy-token-9876543210"
AUTH_HEADERS = {"X-Nexus-Token": API_TOKEN}


def _make_app(
    tmp_path: Path,
    *,
    api_token: str | None = API_TOKEN,
    proxy_token: str | None = None,
    stop_active: bool = True,
) -> tuple[TestClient, Settings, Database]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{(data_dir / 'nexus.db').as_posix()}"
    env: dict[str, str] = {
        "NEXUS_ROOT": str(tmp_path),
        "NEXUS_DATA_DIR": str(data_dir),
        "NEXUS_DATABASE_URL": db_url,
    }
    if api_token is not None:
        env["NEXUS_API_TOKEN"] = api_token
    if proxy_token is not None:
        env["NEXUS_DASHBOARD_PROXY_TOKEN"] = proxy_token
    settings = Settings.load(env=env, root=tmp_path)
    assert settings.stop_file.resolve().is_relative_to(tmp_path.resolve())
    if stop_active:
        settings.stop_file.write_text("stopped for isolated test\n", encoding="utf-8")
    db = Database(db_url)
    db.create_all()
    client = TestClient(create_app(settings, db))
    return client, settings, db


def _audit_rows(db: Database) -> list[AuditLog]:
    with db.session() as s:
        return list(s.scalars(select(AuditLog).order_by(AuditLog.id)))


def _assert_chain_ok(db: Database) -> None:
    with db.session() as s:
        res = audit.verify(s)
    assert res.ok is True, f"audit chain broken at {res.first_bad_id}: {res.reason}"


@pytest.mark.parametrize(
    "payload",
    [
        {"confirm": True},
        {"confirm": True, "reason": ""},
        {"confirm": True, "reason": "   \t\n\u2003\u00a0  "},
        {"confirm": True, "reason": 123},
        {"confirm": True, "reason": None},
    ],
)
def test_resume_rejects_missing_empty_or_whitespace_reason(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    client, settings, db = _make_app(tmp_path)
    resp = client.post("/api/control/resume", headers=AUTH_HEADERS, json=payload)
    assert resp.status_code == 400
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert rows[-1].action == "emergency.resume_rejected"
    assert rows[-1].details["outcome"] == "missing_reason"
    assert rows[-1].details["previous_stop"] is True
    assert rows[-1].details["resulting_stop"] is True
    assert rows[-1].details["confirm"] is True
    _assert_chain_ok(db)


def test_resume_rejects_reason_over_500_chars(tmp_path: Path) -> None:
    client, settings, db = _make_app(tmp_path)
    resp = client.post(
        "/api/control/resume",
        headers=AUTH_HEADERS,
        json={"confirm": True, "reason": "x" * 501},
    )
    assert resp.status_code == 400
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert rows[-1].action == "emergency.resume_rejected"
    assert rows[-1].details["outcome"] == "reason_too_long"
    assert rows[-1].details["reason_length"] == 501
    _assert_chain_ok(db)


@pytest.mark.parametrize(
    "payload",
    [
        {"reason": "owner verified recovery"},
        {"reason": "owner verified recovery", "confirm": False},
        {"reason": "owner verified recovery", "confirm": "true"},
        {"reason": "owner verified recovery", "confirm": 1},
        {"reason": "owner verified recovery", "confirm": None},
    ],
)
def test_resume_rejects_missing_or_non_true_confirmation(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    client, settings, db = _make_app(tmp_path)
    resp = client.post("/api/control/resume", headers=AUTH_HEADERS, json=payload)
    assert resp.status_code == 400
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert rows[-1].action == "emergency.resume_rejected"
    assert rows[-1].details["outcome"] == "missing_confirmation"
    assert rows[-1].details["resulting_stop"] is True
    _assert_chain_ok(db)


@pytest.mark.parametrize(
    "raw_body",
    [b"", b"{bad json", b"[]", b'"string"', b'{"confirm": false, "confirm": true, "reason": "x"}'],
)
def test_resume_rejects_invalid_json_or_non_object_body(
    tmp_path: Path, raw_body: bytes
) -> None:
    client, settings, db = _make_app(tmp_path)
    resp = client.post(
        "/api/control/resume",
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        content=raw_body,
    )
    assert resp.status_code == 400
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert rows[-1].action == "emergency.resume_rejected"
    assert rows[-1].details["outcome"] == "invalid_body"
    _assert_chain_ok(db)


def test_resume_rejects_unauthorized_and_disabled_control(tmp_path: Path) -> None:
    client, settings, db = _make_app(tmp_path)
    r_missing = client.post(
        "/api/control/resume", json={"confirm": True, "reason": "unauthorized attempt"}
    )
    r_wrong = client.post(
        "/api/control/resume",
        headers={"X-Nexus-Token": "wrong-token"},
        json={"confirm": True, "reason": "wrong token attempt"},
    )
    assert r_missing.status_code == 401
    assert r_wrong.status_code == 401
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert len(rows) == 2
    assert all(r.action == "emergency.resume_rejected" for r in rows)
    assert all(r.details["outcome"] == "unauthorized" for r in rows)
    assert all(r.details["authenticated_principal"] == "unauthenticated" for r in rows)
    assert API_TOKEN not in str([r.details for r in rows])
    _assert_chain_ok(db)

    disabled_dir = tmp_path / "disabled"
    c_dis, s_dis, db_dis = _make_app(disabled_dir, api_token=None)
    r_dis = c_dis.post(
        "/api/control/resume",
        headers=AUTH_HEADERS,
        json={"confirm": True, "reason": "disabled endpoint"},
    )
    assert r_dis.status_code == 503
    assert s_dis.stop_file.exists() is True
    dis_rows = _audit_rows(db_dis)
    assert dis_rows[-1].details["outcome"] == "control_disabled"
    _assert_chain_ok(db_dis)


def test_resume_rejects_forged_identity_fields_and_ignores_spoofed_headers(
    tmp_path: Path,
) -> None:
    client, settings, db = _make_app(tmp_path, proxy_token=PROXY_TOKEN)
    # Forged body identity fields are rejected with 400 and STOP remains active.
    resp = client.post(
        "/api/control/resume",
        headers=AUTH_HEADERS,
        json={
            "confirm": True,
            "reason": "spoof attempt",
            "actor": "superadmin",
            "source": "dashboard_proxy",
            "principal": "owner",
        },
    )
    assert resp.status_code == 400
    assert settings.stop_file.exists() is True
    rows = _audit_rows(db)
    assert rows[-1].action == "emergency.resume_rejected"
    assert rows[-1].details["outcome"] == "unexpected_fields"
    assert rows[-1].details["forged_identity_fields"] == ["actor", "principal", "source"]
    assert rows[-1].actor == "api"
    assert rows[-1].details["request_source"] == "direct_api_or_local_proxy"
    assert rows[-1].details["source_verified"] is False

    # Wrong proxy token + spoofed headers never gain dashboard_proxy attribution.
    resp2 = client.post(
        "/api/control/resume",
        headers={
            **AUTH_HEADERS,
            "X-Nexus-Proxy-Token": "forged-proxy-token",
            "X-Nexus-Actor": "admin",
            "X-Nexus-Source": "dashboard_proxy",
        },
        json={"confirm": True, "reason": "direct call with forged headers"},
    )
    assert resp2.status_code == 200
    rows2 = _audit_rows(db)
    final_row = rows2[-1]
    assert final_row.action == "emergency.resume"
    assert final_row.actor == "api"
    assert final_row.details["authenticated_principal"] == "api_token_owner"
    assert final_row.details["request_source"] == "direct_api_or_local_proxy"
    assert final_row.details["source_verified"] is False
    _assert_chain_ok(db)


def test_resume_success_verified_proxy_attribution_and_repeat_noop(tmp_path: Path) -> None:
    client, settings, db = _make_app(tmp_path, proxy_token=PROXY_TOKEN)
    secret_like = "ghp_" + "A1b2C3d4" * 5
    reason = f"  Owner verified readiness ({secret_like})  "
    resp = client.post(
        "/api/control/resume",
        headers={**AUTH_HEADERS, "X-Nexus-Proxy-Token": PROXY_TOKEN},
        json={"confirm": True, "reason": reason},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["stop"] is False
    assert body["previous_stop"] is True
    assert body["status"] == "resumed"
    assert secret_like not in body["reason"]
    assert settings.stop_file.exists() is False

    rows = _audit_rows(db)
    assert [r.action for r in rows] == ["emergency.resume_requested", "emergency.resume"]
    for row in rows:
        assert row.actor == "dashboard_proxy"
        assert row.details["authenticated_principal"] == "api_token_owner"
        assert row.details["request_source"] == "dashboard_proxy"
        assert row.details["source_verified"] is True
        assert row.details["confirm"] is True
        assert row.details["operation"] == "resume"
        assert secret_like not in str(row.details)
    assert rows[1].details["previous_stop"] is True
    assert rows[1].details["resulting_stop"] is False
    assert rows[1].details["outcome"] == "resumed"

    # Repeated resume when already resumed records a noop safely.
    resp_repeat = client.post(
        "/api/control/resume",
        headers={**AUTH_HEADERS, "X-Nexus-Proxy-Token": PROXY_TOKEN},
        json={"confirm": True, "reason": "repeated click after already resumed"},
    )
    assert resp_repeat.status_code == 200
    assert resp_repeat.json()["status"] == "already_resumed"
    assert resp_repeat.json()["previous_stop"] is False
    rows_after = _audit_rows(db)
    assert rows_after[-1].action == "emergency.resume_noop"
    assert rows_after[-1].details["outcome"] == "already_resumed"
    assert rows_after[-1].details["previous_stop"] is False
    assert rows_after[-1].details["resulting_stop"] is False

    # Existing STOP endpoint remains intact.
    r_stop = client.post("/api/control/stop", headers=AUTH_HEADERS)
    assert r_stop.status_code == 200
    assert r_stop.json() == {"stop": True}
    assert settings.stop_file.exists() is True
    _assert_chain_ok(db)


def test_resume_failure_when_unlink_fails_or_stop_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings, db = _make_app(tmp_path)

    # Case 1: OSError during unlink
    orig_unlink = Path.unlink

    def boom_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == settings.stop_file:
            raise OSError("permission denied")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", boom_unlink)
    r1 = client.post(
        "/api/control/resume",
        headers=AUTH_HEADERS,
        json={"confirm": True, "reason": "failure test os error"},
    )
    assert r1.status_code == 500
    assert settings.stop_file.exists() is True
    rows1 = _audit_rows(db)
    assert rows1[-2].action == "emergency.resume_requested"
    assert rows1[-1].action == "emergency.resume_failed"
    assert rows1[-1].details["outcome"] == "failed"
    assert rows1[-1].details["resulting_stop"] is True

    # Case 2: unlink returns without deleting STOP file
    def noop_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == settings.stop_file:
            return
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", noop_unlink)
    r2 = client.post(
        "/api/control/resume",
        headers=AUTH_HEADERS,
        json={"confirm": True, "reason": "failure test file persisted"},
    )
    assert r2.status_code == 500
    assert settings.stop_file.exists() is True
    rows2 = _audit_rows(db)
    assert rows2[-1].action == "emergency.resume_failed"
    assert rows2[-1].details["resulting_stop"] is True
    assert "still present" in rows2[-1].details["error"]
    _assert_chain_ok(db)


# ------------------------------------------------------------------ CLI resume hardening
def _run_cli_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> tuple[int, Settings, Database]:
    from nexus import cli

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{(data_dir / 'nexus.db').as_posix()}"
    monkeypatch.setenv("NEXUS_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NEXUS_DATABASE_URL", db_url)
    settings = Settings.load(
        env={
            "NEXUS_ROOT": str(tmp_path),
            "NEXUS_DATA_DIR": str(data_dir),
            "NEXUS_DATABASE_URL": db_url,
        },
        root=tmp_path,
    )
    assert settings.stop_file.resolve().is_relative_to(tmp_path.resolve())
    db = Database(db_url)
    db.create_all()
    code = cli.main(argv)
    return code, settings, db


def _seed_stop(tmp_path: Path) -> Path:
    stop = tmp_path / "data" / "STOP"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("stopped for isolated cli test\n", encoding="utf-8")
    return stop


def test_cli_resume_rejects_missing_confirm_and_invalid_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = _seed_stop(tmp_path)
    cases = [
        (["resume"], "missing_confirmation"),
        (["resume", "--reason", "valid reason"], "missing_confirmation"),
        (["resume", "--confirm"], "missing_reason"),
        (["resume", "--confirm", "--reason", ""], "missing_reason"),
        (["resume", "--confirm", "--reason", "   \t\n\u2003\u00a0  "], "missing_reason"),
        (["resume", "--confirm", "--reason", "x" * 501], "reason_too_long"),
    ]
    for argv, expected_outcome in cases:
        code, settings, db = _run_cli_isolated(tmp_path, monkeypatch, argv)
        assert code == 2
        assert settings.stop_file == stop and stop.exists() is True
        rows = _audit_rows(db)
        assert rows[-1].actor == "cli"
        assert rows[-1].action == "emergency.resume_rejected"
        assert rows[-1].details["outcome"] == expected_outcome
        assert rows[-1].details["previous_stop"] is True
        assert rows[-1].details["resulting_stop"] is True
        assert rows[-1].details["request_source"] == "cli"
        assert rows[-1].details["authenticated_principal"] == "cli_local_operator"
        _assert_chain_ok(db)


def test_cli_resume_success_redaction_and_already_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = _seed_stop(tmp_path)
    secret_like = "ghp_" + "Z9y8X7w6" * 5
    code, settings, db = _run_cli_isolated(
        tmp_path,
        monkeypatch,
        ["resume", "--reason", f"  Owner verified ({secret_like})  ", "--confirm"],
    )
    assert code == 0
    assert settings.stop_file == stop and stop.exists() is False
    rows = _audit_rows(db)
    assert [r.action for r in rows] == ["emergency.resume_requested", "emergency.resume"]
    for row in rows:
        assert row.actor == "cli"
        assert row.details["confirm"] is True
        assert row.details["operation"] == "resume"
        assert row.details["request_source"] == "cli"
        assert row.details["source_verified"] is True
        assert secret_like not in str(row.details)
    assert rows[1].details["previous_stop"] is True
    assert rows[1].details["resulting_stop"] is False
    assert rows[1].details["outcome"] == "resumed"

    # Calling again while already resumed records noop safely.
    code2, _, db2 = _run_cli_isolated(
        tmp_path,
        monkeypatch,
        ["resume", "--reason", "second call when already resumed", "--confirm"],
    )
    assert code2 == 0
    rows2 = _audit_rows(db2)
    assert rows2[-1].action == "emergency.resume_noop"
    assert rows2[-1].details["outcome"] == "already_resumed"
    assert rows2[-1].details["previous_stop"] is False
    assert rows2[-1].details["resulting_stop"] is False
    _assert_chain_ok(db2)


def test_cli_resume_handles_filesystem_errors_and_persistent_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = _seed_stop(tmp_path)
    orig_unlink = Path.unlink

    def boom_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == stop:
            raise OSError("disk read-only")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", boom_unlink)
    code1, _, db1 = _run_cli_isolated(
        tmp_path,
        monkeypatch,
        ["resume", "--reason", "cli os error test", "--confirm"],
    )
    assert code1 == 1
    assert stop.exists() is True
    rows1 = _audit_rows(db1)
    assert rows1[-2].action == "emergency.resume_requested"
    assert rows1[-1].action == "emergency.resume_failed"
    assert rows1[-1].details["outcome"] == "failed"
    assert rows1[-1].details["resulting_stop"] is True

    def noop_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == stop:
            return
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", noop_unlink)
    code2, _, db2 = _run_cli_isolated(
        tmp_path,
        monkeypatch,
        ["resume", "--reason", "cli persistent stop test", "--confirm"],
    )
    assert code2 == 1
    assert stop.exists() is True
    rows2 = _audit_rows(db2)
    assert rows2[-1].action == "emergency.resume_failed"
    assert rows2[-1].details["resulting_stop"] is True
    assert "still present" in rows2[-1].details["error"]
    _assert_chain_ok(db2)
