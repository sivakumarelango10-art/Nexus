"""Who may NEXUS write to, how often, and under which branch names."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.core.policy.autonomy import (
    AutonomyPolicy,
    OperationDecision,
    is_scan_allowed,
    scan_scope,
    write_scope,
)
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
        return write_scope(self.settings)

    def scan_scope(self) -> frozenset[str] | None:
        return scan_scope(self.settings)

    def is_scan_allowed(self, full_name: str) -> bool:
        return is_scan_allowed(self.settings, full_name)

    def check_scan_repo(self, full_name: str) -> None:
        self.check_stop()
        if not self.is_scan_allowed(full_name):
            raise PolicyViolation(
                f"{full_name} is not in the scan allowlist (NEXUS_SCAN_ALLOWLIST)")

    @property
    def autonomy(self) -> AutonomyPolicy:
        return AutonomyPolicy(self.settings, self.db)

    def check_operation(self, op: str, full_name: str,
                        pin: str | None = None) -> OperationDecision:
        """Autonomy mode / repository policy / approval check for one side effect."""
        self.check_stop()
        return self.autonomy.require(op, full_name, pin)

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
        if name.lower() in (self.settings.fixture_repo.lower(),
                            self.settings.daily_commit_repo.lower()):
            return  # system repositories do not count against the creative budget
        used = self._count("github.repo_created", datetime.now(UTC) - timedelta(days=7))
        if used >= self.settings.max_new_repos_per_week:
            cap = self.settings.max_new_repos_per_week
            raise PolicyViolation(f"weekly new-repository cap reached ({used}/{cap})")

    def check_merge_allowed(self, full_name: str, head_sha: str | None = None) -> None:
        """Merging needs write scope plus the autonomy policy: automatic only where the mode
        and hard rules allow it, otherwise an approval pinned to this exact head SHA."""
        self.check_repo(full_name)
        self.check_operation("merge", full_name, head_sha)
