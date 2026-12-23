"""The commands an update runs. Fixed here: nothing from GitHub, the dashboard or a model
chooses a command. Tests replace the recipe with harmless commands."""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from nexus.config import Settings

# Build results that an update replaces; the old ones are kept until the new version is healthy.
REPLACED = (".venv", "apps/dashboard/node_modules", "apps/dashboard/.next")
_PRIVATE = re.compile(r"^NEXUS_|^GITHUB_|^GH_|^GIT_|TOKEN|SECRET|PASSW|API_?KEY|CREDENTIAL", re.I)


@dataclass(frozen=True)
class Command:
    name: str
    argv: tuple[str, ...]
    cwd: str = "."  # inside the copy or the installation
    timeout_s: float = 900


@dataclass(frozen=True)
class Service:
    """A program started from the tested copy on a free port, and the page that must answer."""

    argv: tuple[str, ...]  # "{port}" and "{api}" are filled in
    path: str
    cwd: str = "."
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Recipe:
    install: tuple[Command, ...]
    database: tuple[Command, ...]
    tests: tuple[Command, ...]
    services: tuple[Service, ...]
    stop: tuple[str, ...]
    start: tuple[str, ...]
    health: tuple[str, ...]
    replaced: tuple[str, ...] = REPLACED


def staged_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The tested copy never sees this installation's settings, tokens or keys."""
    env = {k: v for k, v in os.environ.items()
           if not _PRIVATE.search(k) and k.upper() != "VIRTUAL_ENV"}
    return {**env, **(extra or {})}


def windows_recipe(settings: Settings, scripts: Path, *, dashboard_port: int = 3000
                   ) -> Recipe | None:
    """The real commands, or None when this PC cannot run them. ``scripts`` holds a copy of the
    stop script, so stopping works the same before and after the code changed."""
    uv, npm = shutil.which("uv"), shutil.which("npm.cmd")
    if sys.platform != "win32" or uv is None or npm is None:
        return None
    root = settings.project_root
    dash = "apps/dashboard"
    shell = ("powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File")
    common = ("-Root", str(root), "-ApiPort", str(settings.api_port), "-DashboardPort",
              str(dashboard_port))
    api = f"http://127.0.0.1:{settings.api_port}/api/health"
    return Recipe(
        install=(
            Command("install Python packages", (uv, "sync", "--frozen")),
            Command("install dashboard packages", (npm, "ci"), dash),
            Command("build the dashboard", (npm, "run", "build"), dash)),
        database=(Command("open a copy of the database", (uv, "run", "--no-sync", "nexus",
                                                         "audit-verify")),),
        tests=(Command("run the backend tests", (uv, "run", "--no-sync", "pytest", "-x"),
                       timeout_s=3600),
               Command("run the dashboard tests", (npm, "test"), dash)),
        services=(
            Service((uv, "run", "--no-sync", "nexus", "serve", "--port", "{port}",
                     "--no-background"), "/api/health"),
            Service((npm, "run", "start", "--", "--port", "{port}"), "/api/health", dash,
                    {"NEXUS_API_URL": "{api}"})),
        stop=(*shell, str(scripts / "stop_nexus.ps1"), *common),
        start=(*shell, str(root / "scripts" / "windows" / "start_nexus.ps1"), "-Root", str(root),
               "-DashboardPort", str(dashboard_port), "-NoBrowser", "-Updating",
               "-TimeoutSeconds", "120"),
        health=(api, f"http://127.0.0.1:{dashboard_port}/api/health"))
