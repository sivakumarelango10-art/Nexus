"""Runtime configuration.

Values come from the process environment, then a local git-ignored ``.env`` (which never overrides
real environment variables). Secrets are deliberately *not* modelled here.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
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
    # --- execution sandbox ---
    sandbox_cpus: float = 2.0
    sandbox_memory: str = "4g"
    sandbox_timeout_s: int = 900
    java_image: str = "maven:3.9-eclipse-temurin-21"
    max_repo_size_mb: int = 500
    docker_autostart: bool = True
    docker_start_wait_s: int = 240
    dep_cache: bool = True
    dep_cache_max_mb: int = 10240
    # --- autonomy policy ---
    write_allowlist: tuple[str, ...] = ()
    scan_allowlist: tuple[str, ...] = ()
    branch_push_enabled: bool = False
    branch_push_scope: str = "allowlist"  # off | allowlist | inventory
    branch_push_allowlist: tuple[str, ...] = ()
    branch_push_denylist: tuple[str, ...] = ()
    branch_push_require_protected_default: bool = True
    fixture_repo: str = "nexus-sandbox-fixture"
    fixture_mode_enabled: bool = False
    auto_open_pr: bool = False
    auto_merge: bool = False
    allow_auto_branch_delete: bool = False
    new_repo_visibility: str = "private"
    max_new_repos_per_week: int = 1
    max_prs_per_day: int = 3
    cloud_ai_allowed_repos: tuple[str, ...] = ()
    # --- voice (docs/VOICE.md); a speaker belongs to one model ---
    voice_model: str = "bulbul:v4-flash"
    voice_speaker: str = "simran_en_customer"
    # --- web research in chat, only when the owner asks for it (docs/RESEARCH.md) ---
    research_enabled: bool = True
    research_daily_searches: int = 30
    # --- NEXUS looking after itself (docs/SELF_CARE.md) ---
    self_repo: str = "Nexus"
    self_update: str = "notify"  # off | notify | install (install: nightly, without asking)
    self_repair: str = "notify"  # off | notify | prepare (prepare: one patch a night)
    # --- scheduler (Phase 9) ---
    daily_scan_limit: int = 5
    agent_concurrency: int = 3
    auto_create_projects: bool = True
    min_idea_score: float = 3.0
    backup_keep: int = 14
    # --- notifications (failure alerts) ---
    notify_desktop: bool = False
    notify_desktop_min: str = "WARNING"
    notify_email_to: str | None = None
    notify_email_from: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    notify_email_min: str = "ERROR"
    telegram_chat_id: str | None = None
    notify_telegram_min: str = "ERROR"
    notify_muted: tuple[str, ...] = ()
    notify_dedupe_minutes: int = 360
    notify_retention_days: int = 90
    cycle_time: str = "02:00"  # IST, 24-hour "HH:MM" (NEXUS_CYCLE_TIME also accepts "2:00 AM")
    cycle_grace_hours: float = 1.0
    cycle_stale_minutes: int = 20
    cycle_auto_recover: bool = True
    cycle_catchup_hours: float = 18.0
    cycle_recovery_attempts: int = 3
    cycle_retry_minutes: int = 30
    cycle_recover_min_battery: int = 50
    cycle_recover_needs_internet: bool = True
    # Daily GitHub commit guard (owner request 2026-12-12): from `daily_commit_after` (IST)
    # until midnight, if the owner has no commit contribution that day, NEXUS commits that
    # day's report to its own private log repository and mails/Telegrams what it did.
    daily_commit: bool = True
    daily_commit_repo: str = "nexus-daily-log"
    daily_commit_after: str = "21:00"
    # Public read-only status page on Cloudflare Pages (ops/snapshot.py, owner request
    # 2026-12-12). Off until the owner has logged wrangler in and named the project.
    snapshot_publish: bool = False
    snapshot_project: str | None = None
    snapshot_detail: str = "summary"  # summary | full
    snapshot_every_minutes: int = 60
    api_token: str | None = field(default=None, repr=False)
    dashboard_proxy_token: str | None = field(default=None, repr=False)
    # Raw merged environment (may contain API keys): never printed.
    env: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def self_full_name(self) -> str:
        """NEXUS's own repository."""
        return self.self_repo if "/" in self.self_repo else f"{self.github_owner}/{self.self_repo}"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def workspace_dir(self) -> Path:
        return self.project_root / "workspace"

    @property
    def stop_file(self) -> Path:
        return self.data_dir / "STOP"

    @property
    def daily_commit_full_name(self) -> str:
        return f"{self.github_owner}/{self.daily_commit_repo}"

    @property
    def fixture_full_name(self) -> str:
        return f"{self.github_owner}/{self.fixture_repo}"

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
            sandbox_cpus=float(merged.get("NEXUS_SANDBOX_CPUS") or 2),
            sandbox_memory=merged.get("NEXUS_SANDBOX_MEMORY") or "4g",
            sandbox_timeout_s=int(merged.get("NEXUS_SANDBOX_TIMEOUT_S") or 900),
            java_image=(merged.get("NEXUS_JAVA_IMAGE") or "maven:3.9-eclipse-temurin-21").strip(),
            max_repo_size_mb=int(merged.get("NEXUS_MAX_REPO_SIZE_MB") or 500),
            docker_autostart=_bool(merged.get("NEXUS_DOCKER_AUTOSTART"), True),
            docker_start_wait_s=int(merged.get("NEXUS_DOCKER_START_WAIT_S") or 240),
            dep_cache=_bool(merged.get("NEXUS_DEP_CACHE"), True),
            dep_cache_max_mb=int(merged.get("NEXUS_DEP_CACHE_MAX_MB") or 10240),
            write_allowlist=_csv(merged.get("NEXUS_WRITE_ALLOWLIST")),
            scan_allowlist=_csv(merged.get("NEXUS_SCAN_ALLOWLIST")),
            branch_push_enabled=_bool(merged.get("NEXUS_BRANCH_PUSH_ENABLED"), False),
            branch_push_scope=_branch_push_scope(merged.get("NEXUS_BRANCH_PUSH_SCOPE")),
            branch_push_allowlist=_csv(merged.get("NEXUS_BRANCH_PUSH_ALLOWLIST")),
            branch_push_denylist=_csv(merged.get("NEXUS_BRANCH_PUSH_DENYLIST")),
            branch_push_require_protected_default=_bool(
                merged.get("NEXUS_BRANCH_PUSH_REQUIRE_PROTECTED_DEFAULT"), True),
            fixture_repo=merged.get("NEXUS_FIXTURE_REPO") or "nexus-sandbox-fixture",
            fixture_mode_enabled=_bool(merged.get("NEXUS_FIXTURE_MODE_ENABLED"), False),
            auto_open_pr=_bool(merged.get("NEXUS_AUTO_OPEN_PR"), False),
            auto_merge=_bool(merged.get("NEXUS_AUTO_MERGE"), False),
            allow_auto_branch_delete=_bool(
                merged.get("NEXUS_ALLOW_AUTO_BRANCH_DELETE"), False),
            new_repo_visibility=_visibility(merged.get("NEXUS_NEW_REPO_VISIBILITY")),
            max_new_repos_per_week=int(merged.get("NEXUS_MAX_NEW_REPOS_PER_WEEK") or 1),
            max_prs_per_day=int(merged.get("NEXUS_MAX_PRS_PER_DAY") or 3),
            cloud_ai_allowed_repos=_csv(merged.get("NEXUS_CLOUD_AI_ALLOWED_REPOS")),
            voice_model=(merged.get("NEXUS_VOICE_MODEL") or "bulbul:v4-flash").strip(),
            voice_speaker=(merged.get("NEXUS_VOICE_SPEAKER") or "simran_en_customer").strip(),
            research_enabled=_bool(merged.get("NEXUS_RESEARCH"), True),
            research_daily_searches=max(0, int(
                merged.get("NEXUS_RESEARCH_DAILY_SEARCHES") or 30)),
            self_repo=(merged.get("NEXUS_SELF_REPO") or "Nexus").strip(),
            self_update=_choice(merged.get("NEXUS_SELF_UPDATE"), ("off", "notify", "install")),
            self_repair=_choice(merged.get("NEXUS_SELF_REPAIR"), ("off", "notify", "prepare")),
            daily_scan_limit=int(merged.get("NEXUS_DAILY_SCAN_LIMIT") or 5),
            agent_concurrency=max(1, int(merged.get("NEXUS_AGENT_CONCURRENCY") or 3)),
            auto_create_projects=_bool(merged.get("NEXUS_AUTO_CREATE_PROJECTS"), True),
            min_idea_score=float(merged.get("NEXUS_MIN_IDEA_SCORE") or 3.0),
            backup_keep=int(merged.get("NEXUS_BACKUP_KEEP") or 14),
            notify_desktop=_bool(merged.get("NEXUS_NOTIFY_DESKTOP"), False),
            notify_desktop_min=(merged.get("NEXUS_NOTIFY_DESKTOP_MIN") or "WARNING").upper(),
            notify_email_to=(merged.get("NEXUS_NOTIFY_EMAIL_TO") or "").strip() or None,
            notify_email_from=(merged.get("NEXUS_NOTIFY_EMAIL_FROM") or "").strip() or None,
            smtp_host=(merged.get("NEXUS_SMTP_HOST") or "").strip() or None,
            smtp_port=int(merged.get("NEXUS_SMTP_PORT") or 587),
            smtp_user=(merged.get("NEXUS_SMTP_USER") or "").strip() or None,
            notify_email_min=(merged.get("NEXUS_NOTIFY_EMAIL_MIN") or "ERROR").upper(),
            telegram_chat_id=(merged.get("NEXUS_TELEGRAM_CHAT_ID") or "").strip() or None,
            notify_telegram_min=(merged.get("NEXUS_NOTIFY_TELEGRAM_MIN") or "ERROR").upper(),
            notify_muted=tuple(c.lower() for c in _csv(merged.get("NEXUS_NOTIFY_MUTE"))),
            notify_dedupe_minutes=int(merged.get("NEXUS_NOTIFY_DEDUPE_MINUTES") or 360),
            notify_retention_days=int(merged.get("NEXUS_NOTIFY_RETENTION_DAYS") or 90),
            cycle_time=_clock(merged.get("NEXUS_CYCLE_TIME") or "02:00"),
            cycle_grace_hours=float(merged.get("NEXUS_CYCLE_GRACE_HOURS") or 1),
            cycle_stale_minutes=int(merged.get("NEXUS_CYCLE_STALE_MINUTES") or 20),
            cycle_auto_recover=_bool(merged.get("NEXUS_CYCLE_AUTO_RECOVER"), True),
            cycle_catchup_hours=float(merged.get("NEXUS_CYCLE_CATCHUP_HOURS") or 18),
            cycle_recovery_attempts=max(1, int(merged.get("NEXUS_CYCLE_RECOVERY_ATTEMPTS") or 3)),
            cycle_retry_minutes=max(5, int(merged.get("NEXUS_CYCLE_RETRY_MINUTES") or 30)),
            cycle_recover_min_battery=int(merged.get("NEXUS_CYCLE_RECOVER_MIN_BATTERY") or 50),
            cycle_recover_needs_internet=_bool(merged.get("NEXUS_CYCLE_RECOVER_NEEDS_INTERNET"),
                                               True),
            daily_commit=_bool(merged.get("NEXUS_DAILY_COMMIT"), True),
            daily_commit_repo=(merged.get("NEXUS_DAILY_COMMIT_REPO") or "nexus-daily-log").strip(),
            daily_commit_after=_clock(merged.get("NEXUS_DAILY_COMMIT_AFTER") or "21:00"),
            snapshot_publish=_bool(merged.get("NEXUS_SNAPSHOT_PUBLISH"), False),
            snapshot_project=(merged.get("NEXUS_SNAPSHOT_PROJECT") or "").strip() or None,
            snapshot_detail=_detail(merged.get("NEXUS_SNAPSHOT_DETAIL")),
            snapshot_every_minutes=max(15, int(merged.get("NEXUS_SNAPSHOT_EVERY_MINUTES") or 60)),
            api_token=(merged.get("NEXUS_API_TOKEN") or "").strip() or None,
            dashboard_proxy_token=(merged.get("NEXUS_DASHBOARD_PROXY_TOKEN") or "").strip() or None,
            env=dict(merged),
        )


def _clock(value: str) -> str:
    """Normalise the cycle time ("2:00 AM", "02:00") to 24-hour "HH:MM" (IST)."""
    from nexus.timeutil import parse_clock

    t = parse_clock(value)
    return f"{t.hour:02d}:{t.minute:02d}"


def _detail(value: str | None) -> str:
    """Snapshot detail; anything unknown falls back to the private-safe summary."""
    v = (value or "summary").strip().lower()
    return v if v in ("summary", "full") else "summary"


def _choice(value: str | None, allowed: tuple[str, ...]) -> str:
    """`notify` when unset; anything unknown is `off`."""
    v = (value or "notify").strip().lower()
    return v if v in allowed else "off"


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _branch_push_scope(value: str | None) -> str:
    """Fail closed to 'off' on unrecognised values; 'allowlist' when unset."""
    v = (value or "allowlist").strip().lower()
    return v if v in ("off", "allowlist", "inventory") else "off"


def _visibility(value: str | None) -> str:
    v = (value or "private").strip().lower()
    if v not in ("private", "public"):
        raise ValueError("NEXUS_NEW_REPO_VISIBILITY must be 'private' or 'public'")
    return v
