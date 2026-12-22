"""Regression tests for the three backend items of milestone M3 (docs/NEXUS_2_VISION.md)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from nexus.ai.keys import KEYRING_SERVICE
from nexus.ai.models import AIRequest
from nexus.ai.router import AIRouter
from nexus.autonomy import control
from nexus.config import Settings
from nexus.db.session import Database
from nexus.ops.diagnostics import collect, render
from tests.unit.test_repair import settings_for

# ------------------------------------------------------------------ worker liveness


def _hold_lock(settings: Settings, pid: int) -> Path:
    lock = control.worker_lock_path(settings)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": pid}), encoding="utf-8")
    return lock


@pytest.mark.skipif(sys.platform != "win32", reason="Windows: signal 0 is CTRL_C_EVENT")
def test_worker_liveness_never_signals_a_process_on_windows(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    signalled: list[tuple[int, int]] = []
    # recorded, never delivered: the old code would send a real Ctrl+C event here
    monkeypatch.setattr(os, "kill", lambda pid, sig: signalled.append((pid, sig)))
    settings = settings_for(tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        lock = _hold_lock(settings, child.pid)
        assert control.acquire_worker_lock(settings) is False  # a live worker keeps its lock
        assert child.poll() is None
    finally:
        child.communicate(b"\n", timeout=30)
    # the child has exited (its handle is still open here): the stale lock is taken over
    assert control.acquire_worker_lock(settings) is True
    assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert signalled == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX: signal 0 only checks existence")
@pytest.mark.parametrize(("error", "acquired"), [
    (None, False),                  # running
    (PermissionError, False),       # running, but owned by another user
    (ProcessLookupError, True),     # gone
])
def test_worker_liveness_uses_signal_zero_on_posix(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        error: type[OSError] | None, acquired: bool) -> None:
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        if error is not None:
            raise error

    monkeypatch.setattr(os, "kill", fake_kill)
    settings = settings_for(tmp_path)
    _hold_lock(settings, 424242)
    assert control.acquire_worker_lock(settings) is acquired
    assert calls == [(424242, 0)]


# ------------------------------------------------------------------ cloud key counts


def test_doctor_counts_credential_manager_keys_without_showing_them(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: Database,
        caplog: pytest.LogCaptureFixture) -> None:
    stored = {"GEMINI_API_KEY_01": "stored-gemini-one", "GEMINI_API_KEY_02": "stored-gemini-two",
              "GROQ_API_KEY_01": "stored-groq-one"}

    def lookup(service: str, name: str) -> str | None:
        assert service == KEYRING_SERVICE
        return stored.get(name)

    monkeypatch.setattr("keyring.get_password", lookup)
    # slot 02 is set in both places and must count once
    settings = settings_for(tmp_path, GEMINI_API_KEY_02="env-gemini-two",
                            GROQ_API_KEY_03="env-groq-three")
    with caplog.at_level("DEBUG"):
        report = collect(settings, db, probe=False)
    ai: dict[str, Any] = next(c for c in report["checks"] if c["name"] == "ai")
    assert ai["data"]["cloud_key_slots"] == {"gemini": 2, "groq": 2}
    shown = json.dumps(report) + render(report) + caplog.text
    for value in (*stored.values(), "env-gemini-two", "env-groq-three"):
        assert value not in shown


# ------------------------------------------------------------------ cloud allowlist


def _cloud_allowed(tmp_path: Path, allowed: str, repo: str | None) -> bool:
    settings = settings_for(tmp_path, NEXUS_CLOUD_AI_ALLOWED_REPOS=allowed)
    return AIRouter(settings, slots=[]).cloud_allowed(
        AIRequest("t", "private code", privacy="private"), repo)


@pytest.mark.parametrize(("allowed", "repo"), [
    ("Owner/StoreSide", "owner/storeside"),
    ("owner/storeside", "Owner/StoreSide"),
    ("other/x, OWNER/STORESIDE", "owner/StoreSide"),
    ("*", "owner/anything"),
])
def test_cloud_allowlist_ignores_letter_case(tmp_path: Path, allowed: str, repo: str) -> None:
    assert _cloud_allowed(tmp_path, allowed, repo) is True


@pytest.mark.parametrize(("allowed", "repo"), [
    ("", "owner/storeside"),
    ("Owner/StoreSide", None),
    ("Owner/StoreSide", ""),
    ("*", None),
    ("Owner/StoreSide", "owner/storeside-private"),
    ("Owner/StoreSide-Private", "owner/storeside"),
    ("Owner/StoreSide", "someone/storeside"),
    ("StoreSide", "owner/storeside"),  # a bare name never matched and still does not
    ("Owner/*", "owner/storeside"),    # neither did a pattern
])
def test_cloud_allowlist_is_not_wider_than_before(
        tmp_path: Path, allowed: str, repo: str | None) -> None:
    assert _cloud_allowed(tmp_path, allowed, repo) is False
