"""Who may NEXUS write to, how often, and under which branch names."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.core.policy.autonomy import (
    AutonomyPolicy,
    OperationDecision,
    is_branch_push_allowed,
    is_scan_allowed,
    scan_scope,
    write_scope,
)
from nexus.db.models import AuditLog, Repository
from nexus.db.session import Database

BRANCH_PREFIX = "nexus/"
BRANCH_NAMESPACES = ("fix", "chore", "improve")
RESERVED_BRANCH_NAMES = frozenset({
    "main", "master", "develop", "development", "release", "production", "prod",
    "staging", "default", "head",
})
_BRANCH_RE = re.compile(r"^nexus/(?:fix|chore|improve)/[a-z0-9][a-z0-9._/-]{0,80}$")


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

    def check_operation(
        self,
        op: str,
        full_name: str,
        pin: str | None = None,
        *,
        branch: str | None = None,
        commit_sha: str | None = None,
        parent_sha: str | None = None,
        base_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
        require_claimed_approval: bool = False,
    ) -> OperationDecision:
        """Autonomy mode / repository policy / approval check for one side effect."""
        self.check_stop()
        return self.autonomy.require(
            op,
            full_name,
            pin,
            branch=branch,
            commit_sha=commit_sha,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            claimed_approval_id=claimed_approval_id,
            require_claimed_approval=require_claimed_approval,
        )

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

    def _repo_row(self, full_name: str) -> Repository | None:
        with self.db.session() as s:
            return s.scalars(select(Repository).where(
                func.lower(Repository.full_name) == full_name.strip().lower())).first()

    def check_branch_push_repo(self, full_name: str) -> OperationDecision:
        self.check_stop()
        repo = self._repo_row(full_name)
        allowed, why = is_branch_push_allowed(self.settings, full_name, repo)
        if not allowed:
            raise PolicyViolation(why)
        return self.check_operation("branch_push", full_name)

    def check_contribution_repo(self, full_name: str) -> None:
        """Allow either explicit write_scope or explicitly enabled branch_push inventory."""
        self.check_stop()
        owner = full_name.split("/", 1)[0]
        if owner.lower() != self.settings.github_owner.lower():
            raise PolicyViolation(f"{full_name}: not owned by {self.settings.github_owner}")
        if full_name.lower() in self.write_scope():
            return
        allowed, why = is_branch_push_allowed(self.settings, full_name, self._repo_row(full_name))
        if not allowed:
            raise PolicyViolation(
                f"{full_name} is not authorized for contribution writes ({why})")

    def require_audit_intact(self) -> None:
        from nexus import audit

        with self.db.session() as s:
            res = audit.verify(s)
        if not res.ok:
            raise PolicyViolation(
                f"audit chain integrity failed at id={res.first_bad_id}: {res.reason}")

    def has_audit_event(self, action: str, target: str, **match: object) -> bool:
        with self.db.session() as s:
            rows = s.scalars(select(AuditLog).where(
                AuditLog.action == action,
                func.lower(AuditLog.target) == target.strip().lower(),
            ).order_by(AuditLog.id.desc()).limit(50)).all()
        for row in rows:
            details = dict(row.details or {})
            if all(details.get(k) == v for k, v in match.items()):
                return True
        return False

    def check_branch(self, branch: str, default_branch: str | None) -> None:
        if not branch or branch != branch.strip():
            raise PolicyViolation(f"branch {branch!r} must not be empty or padded")
        lower = branch.lower()
        if default_branch and lower == default_branch.strip().lower():
            raise PolicyViolation("writing to the default branch is prohibited")
        if lower in RESERVED_BRANCH_NAMES or lower.startswith("refs/"):
            raise PolicyViolation(f"branch {branch!r} is reserved and prohibited")
        if (".." in branch or "//" in branch or "@{" in branch or "\\" in branch
                or any(c in branch for c in ("~", "^", ":", "?", "*", "[", " "))
                or branch.endswith((".lock", "/", "."))):
            raise PolicyViolation(f"branch {branch!r} contains forbidden Git ref sequences")
        if len(branch) > 100 or not _BRANCH_RE.match(branch):
            raise PolicyViolation(f"branch {branch!r} must match {_BRANCH_RE.pattern}")
        for seg in branch.split("/"):
            if not seg or seg.startswith(".") or seg.endswith((".lock", ".")):
                raise PolicyViolation(f"branch {branch!r} has an invalid path segment")

    def check_delete_branch(self, full_name: str, branch: str, default_branch: str | None, *,
                            authorized: bool = False) -> None:
        self.check_stop()
        self.check_contribution_repo(full_name)
        self.check_branch(branch, default_branch)
        if not authorized:
            raise PolicyViolation(
                "remote branch deletion is blocked without explicit authorization")
        if not self.settings.allow_auto_branch_delete:
            raise PolicyViolation(
                "automatic remote branch deletion is disabled "
                "(NEXUS_ALLOW_AUTO_BRANCH_DELETE=false)")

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
        fixture_active = (self.settings.fixture_mode_enabled
                          and name.lower() == self.settings.fixture_repo.lower())
        if fixture_active or name.lower() == self.settings.daily_commit_repo.lower():
            return  # system repositories do not count against the creative budget
        used = self._count("github.repo_created", datetime.now(UTC) - timedelta(days=7))
        if used >= self.settings.max_new_repos_per_week:
            cap = self.settings.max_new_repos_per_week
            raise PolicyViolation(f"weekly new-repository cap reached ({used}/{cap})")

    def check_merge_allowed(
        self,
        full_name: str,
        head_sha: str | None = None,
        *,
        branch: str | None = None,
        parent_sha: str | None = None,
        base_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
        require_claimed_approval: bool = False,
    ) -> None:
        """Merging needs contribution authorization plus the autonomy policy: automatic only where
        the mode and hard rules allow it, otherwise an approval pinned to this exact head SHA."""
        self.check_contribution_repo(full_name)
        self.check_operation(
            "merge",
            full_name,
            head_sha,
            branch=branch,
            commit_sha=head_sha,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            claimed_approval_id=claimed_approval_id,
            require_claimed_approval=require_claimed_approval,
        )
