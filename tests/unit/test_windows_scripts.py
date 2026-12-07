"""Static checks on the Windows scripts the scheduled tasks run."""

from __future__ import annotations

import re
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_nexus_task.ps1"


def test_scheduled_runs_never_sync_the_environment() -> None:
    # The always-running API holds .venv\Scripts\nexus.exe. If a scheduled `uv run` tried to
    # reinstall the project (after a pull or a pyproject.toml change), it would fail with
    # os error 32 and the nightly cycle would never start.
    source = WRAPPER.read_text(encoding="utf-8")
    runs = re.findall(r'"run\b[^"]*"', source)
    assert runs, "no uv run command found in the wrapper"
    for command in runs:
        assert "--no-sync" in command, command
    assert any("nexus cycle --scheduled" in c for c in runs)
    assert any("nexus health-check" in c for c in runs)
