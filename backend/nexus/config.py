"""Runtime configuration.

Values come from the process environment, then a local git-ignored ``.env`` (which never overrides
real environment variables). Secrets are deliberately *not* modelled here.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

AUTH_MODES = ("auto", "gh_cli", "anonymous", "github_app")


def load_dotenv(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` .env file. Comments and blank lines are ignored."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


@dataclass(frozen=True)
class Settings:
    project_root: Path
    data_dir: Path
    database_url: str
    github_owner: str
    github_api_url: str
    github_auth_mode: str
    api_host: str
    api_port: int
    http_timeout_s: float
    rate_limit_reserve: int

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @classmethod
    def load(cls, env: Mapping[str, str] | None = None, root: Path | None = None) -> Settings:
        root = root or Path(os.environ.get("NEXUS_ROOT", PROJECT_ROOT))
        merged: dict[str, str] = load_dotenv(root / ".env")
        merged.update(os.environ if env is None else env)

        data_dir = Path(merged.get("NEXUS_DATA_DIR") or root / "data")
        db_default = f"sqlite:///{(data_dir / 'database' / 'nexus.db').as_posix()}"
        auth_mode = (merged.get("GITHUB_AUTH_MODE") or "auto").strip().lower()
        if auth_mode not in AUTH_MODES:
            raise ValueError(f"GITHUB_AUTH_MODE must be one of {AUTH_MODES}, got {auth_mode!r}")

        return cls(
            project_root=root,
            data_dir=data_dir,
            database_url=merged.get("NEXUS_DATABASE_URL") or db_default,
            github_owner=merged.get("NEXUS_GITHUB_OWNER") or "sivakumarelango10-art",
            github_api_url=(merged.get("NEXUS_GITHUB_API_URL") or "https://api.github.com").rstrip(
                "/"
            ),
            github_auth_mode=auth_mode,
            api_host=merged.get("NEXUS_API_HOST") or "127.0.0.1",
            api_port=int(merged.get("NEXUS_API_PORT") or 8765),
            http_timeout_s=float(merged.get("NEXUS_HTTP_TIMEOUT_S") or 20),
            rate_limit_reserve=int(merged.get("NEXUS_RATE_LIMIT_RESERVE") or 10),
        )
