"""The 02:00 IST cycle is never silently skipped: missed, failed and interrupted days are caught
up automatically, at most a few times, only when it is safe (power, internet, no stop)."""

from __future__ import annotations

import asyncio
import json
import os
import time as time_mod
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import AuditLog, CycleRun, Notification, SystemState
from nexus.db.session import Database
from nexus.orchestrator import conditions as cond
from nexus.orchestrator import cycle as cycle_mod
from nexus.orchestrator import launch
from nexus.timeutil import IST, fmt_clock, fmt_ist, parse_clock, to_ist
from tests.unit.test_repair import settings_for

SLOT_LOCAL = datetime(2026, 12, 9, 2, 0, tzinfo=IST)
SLOT = SLOT_LOCAL.astimezone(UTC)
SLOT_DATE = "2026-12-09"


def make(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path, **{
        "NEXUS_NOTIFY_DESKTOP": "true", "NEXUS_CYCLE_TIME": "02:00",
        "NEXUS_CYCLE_CATCHUP_HOURS": "18", **env})
    db = Database(settings.database_url)
    db.create_all()
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY,
                          value=(SLOT - timedelta(hours=1)).isoformat()))
    return settings, db


def recent_slot_time() -> str:
    """An IST slot time 8 hours ago, for tests that run against the real clock."""
    return f"{datetime.now(UTC).astimezone(IST) - timedelta(hours=8):%H:%M}"


def ok(settings: Settings) -> cond.Conditions:
    return cond.evaluate(settings, cond.Power(True, 100), True)


def battery(percent: int) -> Any:
    return lambda s: cond.evaluate(s, cond.Power(False, percent), True)


def offline(settings: Settings) -> cond.Conditions:
    return cond.evaluate(settings, cond.Power(True, 100), False)


def notes(db: Database) -> list[tuple[str, str]]:
    with db.session() as s:
        return [(n.category, n.title) for n in
                s.scalars(select(Notification).order_by(Notification.id))]


# --- IST and the 12-hour clock ---------------------------------------------------------------

def test_ist_is_utc_plus_five_thirty_without_daylight_saving() -> None:
    summer = datetime(2026, 6, 1, 20, 30, tzinfo=UTC)
    winter = datetime(2026, 12, 1, 20, 30, tzinfo=UTC)
    assert to_ist(summer).utcoffset() == to_ist(winter).utcoffset() == timedelta(hours=5,
                                                                                  minutes=30)
    assert to_ist(datetime(2026, 12, 8, 20, 30)) == datetime(2026, 12, 9, 2, 0, tzinfo=IST)


@pytest.mark.parametrize(("text", "expected"), [
    ("02:00", time(2, 0)), ("2:00 AM", time(2, 0)), ("2 am", time(2, 0)),
    ("12:00 AM", time(0, 0)), ("12:15 PM", time(12, 15)), ("11:59 pm", time(23, 59)),
    ("14:30", time(14, 30)),
])
def test_parse_clock_accepts_24_and_12_hour_forms(text: str, expected: time) -> None:
    assert parse_clock(text) == expected


@pytest.mark.parametrize("text", ["", "25:00", "13 PM", "0 AM", "2:61", "two"])
def test_parse_clock_rejects_nonsense(text: str) -> None:
    with pytest.raises(ValueError):
        parse_clock(text)


def test_times_are_shown_in_12_hour_ist() -> None:
    assert fmt_clock(time(0, 5)) == "12:05 AM"
    assert fmt_clock(time(12, 0)) == "12:00 PM"
    assert fmt_clock(time(14, 7)) == "2:07 PM"
    assert fmt_ist(SLOT) == "9 Dec 2026, 2:00 AM IST"
    assert fmt_ist(SLOT, date=False) == "2:00 AM IST"


def test_slot_is_computed_in_ist_whatever_the_pc_time_zone(tmp_path: Path) -> None:
    settings, _db = make(tmp_path)
    # 20:31 UTC on 8 Dec is 02:01 IST on 9 Dec: that is the 9 Dec slot.
    assert cycle_mod._infer_scheduled_slot(settings, datetime(2026, 12, 8, 20, 31,
                                                              tzinfo=UTC)) == SLOT_DATE
    assert cycle_mod._infer_scheduled_slot(settings, datetime(2026, 12, 8, 20, 0,
                                                              tzinfo=UTC)) == "2026-12-08"


# --- catch-up conditions ---------------------------------------------------------------------

def test_conditions_battery_threshold_and_internet(tmp_path: Path) -> None:
    settings, _ = make(tmp_path)
    assert cond.evaluate(settings, cond.Power(True, 10), True).blocked_reason is None
    assert cond.evaluate(settings, cond.Power(False, 49), True).blocked_reason == "on_battery"
    assert cond.evaluate(settings, cond.Power(False, 50), True).blocked_reason is None
    assert cond.evaluate(settings, cond.Power(False, None), True).blocked_reason == "on_battery"
    assert cond.evaluate(settings, cond.Power(None, None), True).blocked_reason is None
    assert cond.evaluate(settings, cond.Power(True, 100), False).blocked_reason == "offline"
    mains_only, _ = make(tmp_path / "m", NEXUS_CYCLE_RECOVER_MIN_BATTERY="101",
                         NEXUS_CYCLE_RECOVER_NEEDS_INTERNET="false")
    assert cond.evaluate(mains_only, cond.Power(False, 100), True).blocked_reason == "on_battery"
    assert cond.evaluate(mains_only, cond.Power(True, 100), False).blocked_reason is None


def test_power_status_reads_this_pc_without_failing() -> None:
    power = cond.power_status()
    assert power.on_mains in (True, False, None)
    assert power.battery_percent is None or 0 <= power.battery_percent <= 100


# --- missed, failed and interrupted days -----------------------------------------------------

def test_missed_day_waits_for_power_and_internet_then_runs(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    calls: list[str | None] = []

    async def runner(*_a: object, scheduled_slot: str | None = None, **_k: object) -> int:
        calls.append(scheduled_slot)
        return 0

    early = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(minutes=30), runner=runner, conditions=ok))
    assert early["action"] == "none" and early["plan"]["missed_slots"] == []  # grace: 1 hour

    on_battery = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=7), runner=runner, conditions=battery(20)))
    assert on_battery["action"] == "waiting" and calls == []
    slot = on_battery["plan"]["missed_slots"][0]
    assert (slot["kind"], slot["blocked_reason"], slot["waiting"]) == ("missed", "on_battery",
                                                                        True)
    asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=7, minutes=5), runner=runner,
        conditions=battery(20)))
    no_net = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=7, minutes=10), runner=runner,
        conditions=offline))
    assert no_net["plan"]["missed_slots"][0]["blocked_reason"] == "offline"
    waiting = [t for c, t in notes(db) if c == "cycle_recovery"]
    assert waiting == ["Catch-up cycle is waiting"] * 2  # once for battery, once for offline

    ran = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=7, minutes=20), runner=runner, conditions=ok))
    assert ran["action"] == "ran" and ran["recovered_slot"] == SLOT_DATE and calls == [SLOT_DATE]
    with db.session() as s:
        actions = list(s.scalars(select(AuditLog.action)))
    assert "cycle.recovery.started" in actions


def test_failed_day_is_retried_with_a_pause_and_a_limit(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_CYCLE_RECOVERY_ATTEMPTS="2",
                        NEXUS_CYCLE_RETRY_MINUTES="30")
    clock = {"now": SLOT + timedelta(minutes=8)}
    with db.session() as s:  # the scheduled 02:00 run failed after 8 minutes
        s.add(CycleRun(trigger="scheduled", scheduled_slot=SLOT_DATE, status="failed",
                       started_at=SLOT, heartbeat_at=clock["now"], finished_at=clock["now"],
                       error="RuntimeError: GitHub unreachable"))
    attempts: list[int] = []

    async def failing(*_a: object, scheduled_slot: str | None = None, **_k: object) -> int:
        attempts.append(1)
        with db.session() as s:
            s.add(CycleRun(trigger="recovery", scheduled_slot=scheduled_slot, status="failed",
                           started_at=clock["now"], heartbeat_at=clock["now"],
                           finished_at=clock["now"] + timedelta(minutes=5)))
        return 1

    def at(minutes: int) -> dict[str, Any]:
        clock["now"] = SLOT + timedelta(minutes=minutes)
        return asyncio.run(cycle_mod.recover_missed_cycles(
            db, settings, now=clock["now"], runner=failing, conditions=ok))

    soon = at(20)
    entry = soon["plan"]["missed_slots"][0]
    assert soon["action"] == "waiting" and entry["kind"] == "failed"
    assert entry["blocked_reason"] == "retry_wait" and attempts == []
    assert at(40)["action"] == "ran" and len(attempts) == 1  # 30 min after the failure
    assert at(60)["plan"]["missed_slots"][0]["blocked_reason"] == "retry_wait"
    second = at(80)
    assert second["action"] == "ran" and second["attempt"] == 2 and len(attempts) == 2
    done = at(200)
    assert done["action"] == "none" and len(attempts) == 2
    assert done["plan"]["missed_slots"][0]["blocked_reason"] == "attempts_exhausted"
    at(260)
    assert [t for c, t in notes(db) if c == "cycle_recovery"] == ["Catch-up cycle gave up"]


def test_interrupted_day_is_retried(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with db.session() as s:  # shut down mid-run; the health check marks it interrupted
        s.add(CycleRun(trigger="scheduled", scheduled_slot=SLOT_DATE, status="running",
                       pid=999_999, started_at=SLOT, heartbeat_at=SLOT + timedelta(minutes=3)))
    calls: list[str | None] = []

    async def runner(*_a: object, scheduled_slot: str | None = None, **_k: object) -> int:
        calls.append(scheduled_slot)
        return 0

    res = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=7), runner=runner, conditions=ok,
        alive=lambda _pid: False))
    assert res["health"]["interrupted"] == 1
    assert res["action"] == "ran" and calls == [SLOT_DATE]


def test_day_that_could_not_be_caught_up_in_time_is_reported(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    res = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=SLOT + timedelta(hours=19), conditions=ok))
    assert res["plan"]["missed_slots"][0]["blocked_reason"] == "outside_catchup_window"
    assert ("cycle_recovery", "Missed cycle could not be caught up") in notes(db)


def test_late_scheduled_start_never_repeats_a_completed_day(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with db.session() as s:  # the catch-up already completed the day
        s.add(CycleRun(trigger="recovery", scheduled_slot=SLOT_DATE, status="succeeded",
                       started_at=SLOT + timedelta(hours=2),
                       heartbeat_at=SLOT + timedelta(hours=2, minutes=8),
                       finished_at=SLOT + timedelta(hours=2, minutes=8)))
    code = asyncio.run(cycle_mod.run_cycle(settings, db, trigger="scheduled",
                                           scheduled_slot=SLOT_DATE))
    assert code == 0
    with db.session() as s:
        last = s.scalars(select(CycleRun).order_by(CycleRun.id.desc())).first()
        assert last is not None and last.status == "skipped"
        assert "already completed" in (last.error or "")
        assert s.get(SystemState, cycle_mod.LOCK_KEY) is None


# --- who starts the catch-up -----------------------------------------------------------------

def test_automatic_request_starts_once_then_cools_down(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    started: list[int] = []

    def launcher(_s: Settings) -> int:
        started.append(1)
        return 4242

    plan = cycle_mod.assess_recovery(db, settings, now=SLOT + timedelta(hours=7),
                                     conditions=ok)
    assert plan["recommended_slot"] == SLOT_DATE
    first = launch.request_automatic_recovery(db, settings, plan, actor="api",
                                              launcher=launcher, now=SLOT + timedelta(hours=7))
    again = launch.request_automatic_recovery(db, settings, plan, actor="scheduler",
                                              launcher=launcher,
                                              now=SLOT + timedelta(hours=7, minutes=5))
    later = launch.request_automatic_recovery(db, settings, plan, actor="api",
                                              launcher=launcher,
                                              now=SLOT + timedelta(hours=7, minutes=20))
    assert (first["started"], again["reason"], later["started"]) == (True, "recently_requested",
                                                                     True)
    assert first["pid"] == 4242 and len(started) == 2
    off, _ = make(tmp_path / "off", NEXUS_CYCLE_AUTO_RECOVER="false")
    assert launch.request_automatic_recovery(db, off, plan, actor="api",
                                             launcher=launcher)["started"] is False
    assert launch.request_automatic_recovery(db, settings, {**plan, "cycle_running": True},
                                             actor="api", launcher=launcher)["started"] is False


def test_scheduled_health_check_starts_the_catch_up_in_its_own_process(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from nexus import cli

    data_dir = tmp_path / "data"
    monkeypatch.setenv("NEXUS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NEXUS_NOTIFY_DESKTOP", "false")
    monkeypatch.delenv("NEXUS_CYCLE_AUTO_RECOVER", raising=False)
    # a slot 8 h ago: inside its catch-up window at any time of day (a fixed 02:00 slot
    # failed this test after 20:00 IST, when that day's window had closed)
    monkeypatch.setenv("NEXUS_CYCLE_TIME", recent_slot_time())
    spawned: list[Settings] = []
    monkeypatch.setattr(launch, "spawn_recovery", lambda s: spawned.append(s) or 777)
    db = Database(f"sqlite:///{(data_dir / 'database' / 'nexus.db').as_posix()}")
    db.create_all()
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY,
                          value=(datetime.now(UTC) - timedelta(days=2)).isoformat()))
    db.dispose()
    assert cli.main(["health-check"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recovery"]["action"] == "started" and out["recovery"]["pid"] == 777
    assert len(spawned) == 1
    assert out["recovery"]["plan"]["timezone"] == "IST (UTC+05:30)"


def test_api_health_loop_starts_the_catch_up(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_CYCLE_TIME=recent_slot_time())
    with db.session() as s:
        marker = s.get(SystemState, cycle_mod.MONITOR_KEY)
        assert marker is not None
        marker.value = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    started: list[int] = []

    def launcher(_s: Settings) -> int:
        started.append(1)
        return 99

    app = create_app(settings, db, health_interval_s=0.05, recovery_launcher=launcher)
    with TestClient(app):
        deadline = time_mod.monotonic() + 10
        while not started and time_mod.monotonic() < deadline:
            time_mod.sleep(0.05)
    assert len(started) == 1  # repeated passes stay inside the cooldown


def test_one_am_slot_crosses_two_am_without_interruption_or_duplicate(tmp_path: Path) -> None:
    """A 01:00 AM IST cycle crossing 02:00 AM IST is never killed, interrupted, or rerun."""
    settings = settings_for(
        tmp_path,
        NEXUS_CYCLE_TIME="01:00",
        NEXUS_CYCLE_GRACE_HOURS="1",
        NEXUS_CYCLE_CATCHUP_HOURS="18",
        NEXUS_CYCLE_AUTO_RECOVER="true",
        NEXUS_NOTIFY_DESKTOP="true",
    )
    db = Database(settings.database_url)
    db.create_all()
    slot_local = datetime(2026, 12, 20, 1, 0, tzinfo=IST)
    slot_utc = slot_local.astimezone(UTC)
    slot_date = "2026-12-20"
    with db.session() as s:
        s.add(SystemState(
            key=cycle_mod.MONITOR_KEY,
            value=(slot_utc - timedelta(hours=1)).isoformat(),
        ))
        run = CycleRun(
            trigger="scheduled",
            scheduled_slot=slot_date,
            status="running",
            pid=os.getpid(),
            started_at=slot_utc + timedelta(minutes=2),
            heartbeat_at=slot_utc + timedelta(hours=1, minutes=5),
        )
        s.add(run)
        s.flush()
        run_id = run.id
    assert cycle_mod.acquire_lock(db, run_id)

    after_2am = slot_utc + timedelta(hours=1, minutes=15)  # 02:15 IST
    calls: list[str] = []

    async def spy(*_a: object, **_k: object) -> int:
        calls.append("ran")
        return 0

    rec = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=after_2am, runner=spy, conditions=ok,
    ))
    assert rec["action"] == "none"
    assert rec["health"] == {
        "interrupted": 0, "unresponsive": 0, "missed": 0, "stalled_jobs": 0
    }
    assert rec["plan"]["cycle_running"] is True
    assert calls == []

    # A second cycle launched at 02:15 AM by Task Scheduler or manually skips safely (exit 3)
    dup_code = asyncio.run(
        cycle_mod.run_cycle(settings, db, trigger="scheduled", scheduled_slot=slot_date)
    )
    assert dup_code == 3
    with db.session() as s:
        still_running = s.get(CycleRun, run_id)
        assert still_running is not None and still_running.status == "running"
    cycle_mod.release_lock(db, run_id)


def test_offline_one_am_cycle_recovers_once_when_morning_reconnect_happens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline at 01:00–02:00 AM IST -> reconnect at 07:30 AM runs exactly one catch-up."""
    settings = settings_for(
        tmp_path,
        NEXUS_CYCLE_TIME="01:00",
        NEXUS_CYCLE_GRACE_HOURS="1",
        NEXUS_CYCLE_CATCHUP_HOURS="18",
        NEXUS_CYCLE_AUTO_RECOVER="true",
        NEXUS_NOTIFY_DESKTOP="false",
    )
    db = Database(settings.database_url)
    db.create_all()
    slot_local = datetime(2026, 12, 20, 1, 0, tzinfo=IST)
    slot_utc = slot_local.astimezone(UTC)
    slot_date = "2026-12-20"
    with db.session() as s:
        s.add(SystemState(
            key=cycle_mod.MONITOR_KEY,
            value=(slot_utc - timedelta(hours=2)).isoformat(),
        ))

    # At 01:45 AM (inside 1–2 AM window), still in grace period
    early = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot_utc + timedelta(minutes=45), conditions=ok,
    ))
    assert early["action"] == "none"

    # At 07:30 AM while still offline/battery: blocked, does NOT run
    morning = slot_utc + timedelta(hours=6, minutes=30)
    while_offline = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=morning, conditions=offline,
    ))
    assert while_offline["action"] == "waiting"
    assert while_offline["plan"]["missed_slots"][0]["blocked_reason"] == "offline"

    # Reconnects on mains power: runs real tracked cycle once, records start/completion/recovered
    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle", lambda *_a: [])

    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        return {"succeeded": 1, "failed": 0, "retried": 0, "stopped": 0}

    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)
    ran = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=morning + timedelta(minutes=5), conditions=ok,
    ))
    assert ran["action"] == "ran" and ran["recovered"] is True
    assert ran["recovered_slot"] == slot_date

    # Same morning reconnect again or delayed scheduled task cannot rerun the same day
    again = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=morning + timedelta(minutes=30), conditions=ok,
    ))
    assert again["action"] == "none"
    late_sched = asyncio.run(
        cycle_mod.run_cycle(settings, db, trigger="scheduled", scheduled_slot=slot_date)
    )
    assert late_sched == 0

    with db.session() as s:
        runs = list(s.scalars(select(CycleRun).order_by(CycleRun.id)))
        actions = [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]
    assert [(r.trigger, r.status) for r in runs] == [
        ("recovery", "succeeded"), ("scheduled", "skipped")
    ]
    assert "cycle.recovery.started" in actions
    assert "cycle.started" in actions
    assert "cycle.succeeded" in actions
    assert "cycle.recovery.recovered" in actions
    assert "cycle.skipped" in actions


def test_h01_scratch_isolation_for_spawn_recovery_and_cli_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scratch CLI health-check skips live service ensure and subprocesses inherit scratch scope."""
    import subprocess
    import sys

    from nexus import cli
    from nexus.ops import services as services_mod

    scratch_root = tmp_path / "scratch"
    (scratch_root / "data" / "database").mkdir(parents=True)
    scratch_db = Database(
        f"sqlite:///{(scratch_root / 'data' / 'database' / 'nexus.db').as_posix()}"
    )
    try:
        scratch_db.create_all()
    finally:
        scratch_db.dispose()

    monkeypatch.setenv("NEXUS_ROOT", str(scratch_root))
    monkeypatch.setenv("NEXUS_DATA_DIR", str(scratch_root / "data"))
    monkeypatch.setenv(
        "NEXUS_DATABASE_URL",
        f"sqlite:///{(scratch_root / 'data' / 'database' / 'nexus.db').as_posix()}",
    )
    monkeypatch.setenv("NEXUS_SCAN_ALLOWLIST", "nexus-sandbox-fixture")
    monkeypatch.setenv("NEXUS_DAILY_CHECK", "false")
    monkeypatch.setenv("NEXUS_CYCLE_AUTO_RECOVER", "false")
    monkeypatch.setenv("NEXUS_NOTIFY_DESKTOP", "false")

    def boom_ensure(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("scratch health-check must not start production services")

    monkeypatch.setattr(services_mod, "ensure_services", boom_ensure)
    assert cli.main(["health-check"]) == 0

    # spawn_recovery must override ambient parent env vars with Settings values
    monkeypatch.setenv("NEXUS_SCAN_ALLOWLIST", "restaurant,storeside,safeguard")
    monkeypatch.setenv("NEXUS_WRITE_ALLOWLIST", "restaurant")
    monkeypatch.setenv("NEXUS_BRANCH_PUSH_ENABLED", "true")
    monkeypatch.setenv("NEXUS_DAILY_CHECK", "true")
    monkeypatch.setenv("NEXUS_AUTO_OPEN_PR", "true")
    monkeypatch.setenv("NEXUS_AUTO_MERGE", "true")

    scratch_settings = Settings.load(
        env={
            "NEXUS_ROOT": str(scratch_root),
            "NEXUS_DATA_DIR": str(scratch_root / "data"),
            "NEXUS_SCAN_ALLOWLIST": "nexus-sandbox-fixture",
            "NEXUS_DAILY_CHECK": "false",
        },
        root=scratch_root,
    )
    seen_env: dict[str, str] = {}

    class FakePopen:
        pid = 1234

        def __init__(self, _argv: list[str], **kwargs: Any) -> None:
            seen_env.update(kwargs["env"])

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", FakePopen)
        assert launch.spawn_recovery(scratch_settings) == 1234
    assert seen_env["NEXUS_ROOT"] == str(scratch_root)
    assert seen_env["NEXUS_DATA_DIR"] == str(scratch_root / "data")
    assert seen_env["NEXUS_DATABASE_URL"] == scratch_settings.database_url
    assert seen_env["NEXUS_SCAN_ALLOWLIST"] == "nexus-sandbox-fixture"
    assert seen_env["NEXUS_WRITE_ALLOWLIST"] == ""
    assert seen_env["NEXUS_BRANCH_PUSH_ENABLED"] == "false"
    assert seen_env["NEXUS_DAILY_CHECK"] == "false"
    assert seen_env["NEXUS_AUTO_OPEN_PR"] == "false"
    assert seen_env["NEXUS_AUTO_MERGE"] == "false"

    # A child Python process launched under pytest with only NEXUS_DATA_DIR set must not
    # inherit a host NEXUS_DATABASE_URL pointing elsewhere.
    child_env = dict(os.environ)
    iso_data = tmp_path / "sub_iso_data"
    child_env["NEXUS_DATA_DIR"] = str(iso_data)
    child_env.pop("NEXUS_DATABASE_URL", None)
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "nexus.cli", "health-check"],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (iso_data / "database" / "nexus.db").exists()
