"""Dashboard missed-cycle recovery action, its process launcher, and the Telegram chat finder."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import AuditLog, SystemState
from nexus.db.session import Database
from nexus.notify.service import DeliveryError
from nexus.notify.telegram_setup import find_chats
from nexus.orchestrator import cycle as cycle_mod
from nexus.orchestrator import launch
from tests.unit.test_repair import settings_for

TOKEN = "t0k-recovery"
HEADERS = {"X-Nexus-Token": TOKEN}


def missed_slot_setup(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    """A scheduled slot 8 hours ago that never ran: past the 6 h grace, inside the 18 h
    catch-up window. Monitoring began two days ago."""
    slot_local = datetime.now().astimezone() - timedelta(hours=8)
    settings = settings_for(tmp_path, NEXUS_API_TOKEN=TOKEN,
                            NEXUS_CYCLE_TIME=f"{slot_local:%H:%M}", NEXUS_CYCLE_GRACE_HOURS="6",
                            NEXUS_CYCLE_CATCHUP_HOURS="18", **env)
    db = Database(settings.database_url)
    db.create_all()
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY,
                          value=(datetime.now(UTC) - timedelta(days=2)).isoformat()))
    return settings, db


class Launcher:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, _settings: Settings) -> int:
        self.calls += 1
        return 4242


def test_recovery_plan_lists_the_missed_slot(tmp_path: Path) -> None:
    settings, db = missed_slot_setup(tmp_path)
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        plan = http.get("/api/cycles/recovery").json()
    assert plan["recommended_slot"] is not None
    eligible = [m for m in plan["missed_slots"] if m["eligible"]]
    assert [m["slot_date"] for m in eligible] == [plan["recommended_slot"]]
    assert plan["requested_at"] is None and plan["emergency_stop"] is False


def test_recover_needs_the_token_and_starts_one_process(tmp_path: Path) -> None:
    settings, db = missed_slot_setup(tmp_path)
    launcher = Launcher()
    with TestClient(create_app(settings, db, health_interval_s=0,
                               recovery_launcher=launcher)) as http:
        assert http.post("/api/cycles/recover").status_code == 401
        assert http.post("/api/cycles/recover",
                         headers={"X-Nexus-Token": "wrong"}).status_code == 401
        assert launcher.calls == 0
        started = http.post("/api/cycles/recover", headers=HEADERS)
        assert started.status_code == 202
        assert started.json()["started"] is True and started.json()["pid"] == 4242
        again = http.post("/api/cycles/recover", headers=HEADERS)
        assert again.status_code == 429  # double click / second tab: no second process
        assert http.get("/api/cycles/recovery").json()["requested_at"] is not None
    assert launcher.calls == 1
    with db.session() as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert actions.count("cycle.recovery.requested") == 1


def test_recover_is_refused_when_nothing_is_eligible(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, NEXUS_API_TOKEN=TOKEN)
    db = Database(settings.database_url)
    db.create_all()
    launcher = Launcher()
    with TestClient(create_app(settings, db, health_interval_s=0,
                               recovery_launcher=launcher)) as http:
        refused = http.post("/api/cycles/recover", headers=HEADERS)
    assert refused.status_code == 409 and launcher.calls == 0


def test_recover_is_refused_during_emergency_stop(tmp_path: Path) -> None:
    settings, db = missed_slot_setup(tmp_path)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stopped", encoding="utf-8")
    launcher = Launcher()
    with TestClient(create_app(settings, db, health_interval_s=0,
                               recovery_launcher=launcher)) as http:
        plan = http.get("/api/cycles/recovery").json()
        refused = http.post("/api/cycles/recover", headers=HEADERS)
    assert plan["emergency_stop"] is True and plan["recommended_slot"] is None
    assert refused.status_code == 409 and "emergency_stop" in refused.json()["detail"]
    assert launcher.calls == 0


def test_launcher_failure_is_reported_not_raised(tmp_path: Path) -> None:
    settings, db = missed_slot_setup(tmp_path)

    def broken(_settings: Settings) -> int:
        raise OSError("no python")

    with TestClient(create_app(settings, db, health_interval_s=0,
                               recovery_launcher=broken)) as http:
        failed = http.post("/api/cycles/recover", headers=HEADERS)
    assert failed.status_code == 500 and "no python" not in failed.text


def test_spawn_recovery_uses_a_fixed_command_and_logs(tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    settings = settings_for(tmp_path)
    seen: dict[str, Any] = {}

    class FakePopen:
        pid = 99

        def __init__(self, args: list[str], **kwargs: Any) -> None:
            seen["args"], seen["kwargs"] = args, kwargs

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert launch.spawn_recovery(settings) == 99
    assert seen["args"] == [sys.executable, "-m", "nexus.cli", "health-check", "--recover"]
    assert "shell" not in seen["kwargs"] and seen["kwargs"]["cwd"] == settings.project_root
    assert (settings.log_dir / launch.RECOVERY_LOG).exists()
    assert not (settings.log_dir / "scheduler.log").exists()  # the wrapper's file stays its own


CHILD = r"""
import sys, time
time.sleep(float(sys.argv[1]))
sys.stdout.write("child line written after the marker\n")
sys.stdout.flush()
"""


def test_a_childs_output_never_overwrites_lines_appended_after_it_started(
        tmp_path: Path) -> None:
    """D-15: a detached child's inherited log handle must append, not write at a fixed
    position. Real processes: the child writes after another writer appended a line."""
    log = tmp_path / "shared.log"
    log.write_text("existing line\n", encoding="utf-8")
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    fd = launch.append_only_fd(log)
    try:
        child = subprocess.Popen([sys.executable, str(script), "1.5"],  # noqa: S603
                                 stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT)
    finally:
        os.close(fd)
    with log.open("ab") as other:  # e.g. the task wrapper's end line
        other.write(b'{"wrapper":"end","exit":0}\n')
    assert child.wait(timeout=30) == 0
    assert log.read_text(encoding="utf-8").splitlines() == [
        "existing line", '{"wrapper":"end","exit":0}', "child line written after the marker"]


# ---------------------------------------------------------------- telegram chat finder
BOT_TOKEN = "123456789:" + "Z9y8X7w6V5" * 4  # fake, built so scanners skip it


def test_find_chats_lists_each_chat_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    updates = {"ok": True, "result": [
        {"message": {"chat": {"id": 111, "type": "private", "first_name": "Siva"}}},
        {"message": {"chat": {"id": -200, "type": "group", "title": "Ops"}}},
        {"message": {"chat": {"id": 111, "type": "private", "first_name": "Siva"}}},
        {"edited_message": {"chat": {"id": 5}}},
    ]}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=updates)

    chats = find_chats(httpx.MockTransport(handler))
    assert [c["id"] for c in chats] == [111, -200]
    assert chats[0] == {"id": 111, "type": "private", "name": "Siva"}
    assert seen and seen[0].endswith("/getUpdates")


@pytest.mark.parametrize("status", [401, 404])
def test_find_chats_rejected_token_never_leaks(monkeypatch: pytest.MonkeyPatch,
                                               status: int) -> None:
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, json={"ok": False}))
    with pytest.raises(DeliveryError) as info:
        find_chats(transport)
    assert info.value.permanent and BOT_TOKEN not in str(info.value)


def test_find_chats_network_error_never_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", BOT_TOKEN)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    with pytest.raises(DeliveryError) as info:
        find_chats(httpx.MockTransport(handler))
    assert BOT_TOKEN not in str(info.value) and "ConnectError" in str(info.value)


def test_find_chats_without_a_token_says_how_to_set_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEXUS_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr("nexus.notify.channels._keyring_get", lambda _name: None)
    with pytest.raises(DeliveryError) as info:
        find_chats(httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    assert "nexus keys set" in str(info.value)
