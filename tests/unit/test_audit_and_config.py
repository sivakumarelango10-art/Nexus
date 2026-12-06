from sqlalchemy import update

from nexus import audit
from nexus.config import Settings, load_dotenv
from nexus.db.models import AuditLog
from nexus.redaction import MASK
from tests.conftest import FAKE_TOKEN


def test_audit_chain_verifies(db) -> None:  # type: ignore[no-untyped-def]
    with db.session() as s:
        for i in range(5):
            audit.append(s, "test", "thing.happened", f"t{i}", {"i": i})
    with db.session() as s:
        result = audit.verify(s)
    assert result.ok and result.entries == 5


def test_audit_detects_tampering(db) -> None:  # type: ignore[no-untyped-def]
    with db.session() as s:
        for i in range(3):
            audit.append(s, "test", "thing.happened", f"t{i}", {"i": i})
    with db.session() as s:
        s.execute(update(AuditLog).where(AuditLog.id == 2).values(action="something.else"))
    with db.session() as s:
        result = audit.verify(s)
    assert not result.ok
    assert result.first_bad_id == 2


def test_audit_detects_deleted_entry(db) -> None:  # type: ignore[no-untyped-def]
    with db.session() as s:
        for i in range(3):
            audit.append(s, "test", "thing.happened", f"t{i}", {"i": i})
    with db.session() as s:
        s.delete(s.get(AuditLog, 2))
    with db.session() as s:
        assert audit.verify(s).first_bad_id == 3


def test_audit_details_are_redacted(db) -> None:  # type: ignore[no-untyped-def]
    with db.session() as s:
        entry = audit.append(s, "test", "x", None, {"note": f"leak {FAKE_TOKEN}", "token": "abc"})
    assert FAKE_TOKEN not in str(entry.details)
    assert entry.details["token"] == MASK
    with db.session() as s:
        assert audit.verify(s).ok


def test_dotenv_parsing_and_env_precedence(tmp_path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".env").write_text(
        "# comment\nNEXUS_GITHUB_OWNER=from-file\nNEXUS_API_PORT='9000'\n\nBROKEN\n",
        encoding="utf-8",
    )
    assert load_dotenv(tmp_path / ".env") == {"NEXUS_GITHUB_OWNER": "from-file",
                                              "NEXUS_API_PORT": "9000"}
    s = Settings.load(env={"NEXUS_GITHUB_OWNER": "from-env"}, root=tmp_path)
    assert s.github_owner == "from-env"
    assert s.api_port == 9000
    assert s.api_host == "127.0.0.1"
    assert s.database_url.endswith("data/database/nexus.db")


def test_invalid_auth_mode_rejected(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import pytest

    with pytest.raises(ValueError):
        Settings.load(env={"GITHUB_AUTH_MODE": "root"}, root=tmp_path)
