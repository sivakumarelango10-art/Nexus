"""Who may NEXUS write to, how often, and under which branch names."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.db.models import AuditLog
from nexus.db.session import Database

BRANCH_PREFIX = "nexus/"
_BRANCH_RE = re.compile(r"^nexus/[a-z0-9][a-z0-9._/-]{0,90}$")


class PolicyViolation(RuntimeError):
    """An attempted side effect is not allowed. Never caught to 'try anyway'."""


class WritePolicy:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    # ------------------------------------------------------------------ scope
    def write_scope(self) -> frozenset[str]:
        owner = self.settings.github_owner
        names = {self.settings.fixture_full_name.lower()}
        for entry in self.settings.write_allowlist:
            full = entry if "/" in entry else f"{owner}/{entry}"
            names.add(full.lower())
        return frozenset(names)

    def check_stop(self) -> None:
        if self.settings.stop_file.exists():
            raise PolicyViolation(f"emergency stop is active ({self.settings.stop_file})")

    def check_repo(self, full_name: str) -> None:
        self.check_stop()
        owner = full_name.split("/", 1)[0]
        if owner.lower() != self.settings.github_owner.lower():
            raise PolicyViolation(f"{full_name}: not owned by {self.settings.github_owner}")
        if full_name.lower() not in self.write_scope():
            raise PolicyViolation(
                f"{full_name} is not in the write allowlist (NEXUS_WRITE_ALLOWLIST); "
                "existing repositories are never modified without explicit approval")

    def check_branch(self, branch: str, default_branch: str | None) -> None:
        if not _BRANCH_RE.match(branch) or ".." in branch or branch.endswith((".lock", "/")):
            raise PolicyViolation(f"branch {branch!r} must match {_BRANCH_RE.pattern}")
        if default_branch and branch == default_branch:
            raise PolicyViolation("writing to the default branch is prohibited")

    # ------------------------------------------------------------------ budgets
    def _count(self, action: str, since: datetime) -> int:
        with self.db.session() as s:
            return int(s.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.action == action, AuditLog.created_at >= since.isoformat())) or 0)

    def check_pr_budget(self) -> None:
        used = self._count("github.pr_opened", datetime.now(UTC) - timedelta(days=1))
        if used >= self.settings.max_prs_per_day:
            raise PolicyViolation(f"daily PR cap reached ({used}/{self.settings.max_prs_per_day})")

    def check_new_repo(self, name: str, private: bool) -> None:
        self.check_stop()
        if not private and self.settings.new_repo_visibility != "public":
            raise PolicyViolation("new repositories must be private (NEXUS_NEW_REPO_VISIBILITY)")
        if name.lower() == self.settings.fixture_repo.lower():
            return  # the system fixture does not count against the creative budget
        used = self._count("github.repo_created", datetime.now(UTC) - timedelta(days=7))
        if used >= self.settings.max_new_repos_per_week:
            cap = self.settings.max_new_repos_per_week
            raise PolicyViolation(f"weekly new-repository cap reached ({used}/{cap})")

    def check_merge_allowed(self, full_name: str) -> None:
        self.check_repo(full_name)
        if not self.settings.auto_merge:
            raise PolicyViolation("automatic merge is disabled (NEXUS_AUTO_MERGE=false)")
