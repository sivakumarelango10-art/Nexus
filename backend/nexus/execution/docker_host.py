"""Make sure the Docker engine is reachable before work that needs the sandbox.

The nightly cycle runs unattended. Docker Desktop is often not running at that hour (it does not
start until someone signs in and opens it). When it is down, every scan would fail for a reason
that has nothing to do with the repository. So the cycle checks first and, if allowed
(`NEXUS_DOCKER_AUTOSTART`, on by default), starts the owner's own Docker Desktop and waits for
the engine. It never installs, reconfigures or restarts anything, and never touches WSL.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from nexus.config import Settings
from nexus.execution.sandbox import DockerSandbox

log = logging.getLogger(__name__)


@dataclass
class DockerStatus:
    available: bool
    started: bool = False
    waited_s: float = 0.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def docker_desktop_candidates(env: Mapping[str, str]) -> list[Path]:
    """Where Docker Desktop installs itself on Windows (per-user first, then machine-wide)."""
    out: list[Path] = []
    if env.get("LOCALAPPDATA"):
        out.append(Path(env["LOCALAPPDATA"]) / "Programs" / "DockerDesktop" / "Docker Desktop.exe")
    for key in ("ProgramFiles", "ProgramW6432"):
        if env.get(key):
            out.append(Path(env[key]) / "Docker" / "Docker" / "Docker Desktop.exe")
    return out


def _launch(exe: Path) -> None:
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    subprocess.Popen([str(exe)], close_fds=True, creationflags=flags,  # noqa: S603 - fixed path
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def ensure_docker(settings: Settings, *, sandbox: DockerSandbox | None = None,
                  env: Mapping[str, str] | None = None,
                  launcher: Callable[[Path], None] | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic,
                  poll_s: float = 5.0) -> DockerStatus:
    box = sandbox or DockerSandbox()
    if box.available():
        return DockerStatus(True, detail="engine reachable")
    if not settings.docker_autostart:
        return DockerStatus(False, detail="engine not reachable; autostart is off "
                                          "(NEXUS_DOCKER_AUTOSTART=false)")
    if os.name != "nt" and env is None:
        return DockerStatus(False, detail="engine not reachable; autostart is Windows-only")
    exe = next((p for p in docker_desktop_candidates(env if env is not None else os.environ)
                if p.is_file()), None)
    if exe is None:
        return DockerStatus(False, detail="engine not reachable and Docker Desktop was not found")
    try:
        (launcher or _launch)(exe)
    except OSError as exc:
        return DockerStatus(False, detail=f"could not start Docker Desktop: {exc}")
    log.info("Docker engine not reachable; started Docker Desktop and waiting")
    start = clock()
    while clock() - start < settings.docker_start_wait_s:
        sleep(poll_s)
        if box.available():
            return DockerStatus(True, started=True, waited_s=round(clock() - start, 1),
                                detail="started Docker Desktop")
    return DockerStatus(False, started=True, waited_s=round(clock() - start, 1),
                        detail=f"started Docker Desktop but the engine was not ready after "
                               f"{settings.docker_start_wait_s} s")
