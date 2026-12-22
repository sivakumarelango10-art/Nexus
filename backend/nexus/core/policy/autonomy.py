"""Autonomy modes, repository policies and approval checks.

Five modes decide what NEXUS may do on its own (docs/AUTONOMY.md):

    1 observe     read-only scanning and reporting
    2 analyze     + AI diagnosis and recommendations
    3 assist      + prepare and verify patches locally; every PR and merge needs a person
    4 controlled  + open PRs on its own for approved finding categories within change limits
    5 full        + merge on its own through the merge gate, where the hard rules allow it

The effective permission of an operation is the *strictest* of: the mode's default, the global
operation override, the repository operation override and the hard rules below. Nothing can make
a repository looser than the global limit, and no setting can loosen a hard rule:

- the emergency stop denies every side effect;
- a repository outside NEXUS_WRITE_ALLOWLIST (other than the private fixture) is never written;
- a real repository is never merged without a person's approval;
- a new repository is never created without a person's approval (except the private fixture);
- archived, disabled or inaccessible repositories are never written;
- `NEXUS_AUTO_MERGE=false` turns every automatic merge into an approval.

Repository content and model output never reach this module as instructions: inputs are the
owner's settings, the database and the repository's metadata.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nexus.config import Settings
from nexus.core.policy.risk import TIERS
from nexus.db.models import (
    Approval,
    AuditLog,
    OperationIntent,
    Repository,
    RepositoryPolicy,
    SystemState,
)
from nexus.db.session import Database
from nexus.db.validators import (
    UNICODE_WHITESPACE_STR,
    is_valid_actor_identifier,
    is_valid_canonical_timestamp,
    parse_canonical_timestamp,
)

MODES: dict[int, str] = {1: "observe", 2: "analyze", 3: "assist", 4: "controlled", 5: "full"}
MODE_SUMMARY: dict[int, str] = {
    1: "Read-only monitoring and reporting.",
    2: "Diagnosis, research and recommendations; nothing is changed.",
    3: "Prepares and verifies patches; a person approves every pull request and merge.",
    4: "Opens pull requests on its own for approved categories; merges need a person.",
    5: "Runs the whole pipeline, merging through the gate only where the hard rules allow.",
}
OPERATIONS = ("scan", "ai_analysis", "propose_patch", "branch_push",
              "open_pr", "merge", "create_repo")
REPO_OPERATIONS = OPERATIONS[:-1]  # create_repo is global
PERMISSIONS = ("deny", "approval", "allow")  # strictest first
_A, _P, _D = "allow", "approval", "deny"
MODE_DEFAULTS: dict[int, dict[str, str]] = {
    1: {"scan": _A, "ai_analysis": _D, "propose_patch": _D, "branch_push": _D,
        "open_pr": _D, "merge": _D, "create_repo": _D},
    2: {"scan": _A, "ai_analysis": _A, "propose_patch": _D, "branch_push": _D,
        "open_pr": _D, "merge": _D, "create_repo": _D},
    3: {"scan": _A, "ai_analysis": _A, "propose_patch": _A, "branch_push": _A,
        "open_pr": _P, "merge": _P, "create_repo": _P},
    4: {"scan": _A, "ai_analysis": _A, "propose_patch": _A, "branch_push": _A,
        "open_pr": _A, "merge": _P, "create_repo": _P},
    5: {"scan": _A, "ai_analysis": _A, "propose_patch": _A, "branch_push": _A,
        "open_pr": _A, "merge": _A, "create_repo": _P},
}
APPROVAL_KINDS = ("branch_push", "open_pr", "merge", "create_repo")
IMPROVEMENT_CATEGORIES = (
    "tests",
    "maintainability",
    "accessibility",
    "performance",
    "documentation",
    "reliability",
)
REPAIR_CATEGORIES = (
    "build",
    "type",
    "lint",
    "security",
    "test",
    "dependency",
    "secret",
    "environment",
    *IMPROVEMENT_CATEGORIES,
)
DEFAULT_REPAIR_CATEGORIES = ("lint", "type", "test", "build")
AUTO_RISKS = ("low", "medium")  # the loosest automatic risk ceiling a policy may set
ROLLBACKS = ("delete_branch", "keep_branch")
DEFAULT_LIMITS = {"max_risk": "low", "max_files": 3, "max_lines": 60, "max_prs_per_day": 1,
                  "rollback": "keep_branch"}
HARD_MAX_FILES, HARD_MAX_LINES, HARD_MAX_PRS = 10, 300, 10
MIN_REASON = 5

K_GLOBAL, K_DEFAULT, K_OPS, K_BEFORE_KILL = (
    "autonomy.global_mode", "autonomy.default_mode", "autonomy.global_ops",
    "autonomy.mode_before_kill")


class AutonomyError(ValueError):
    """An invalid autonomy setting (bad mode, operation, permission or missing reason)."""


def _normalize_repo(entry: str, owner: str) -> str:
    return (entry if "/" in entry else f"{owner}/{entry}").strip().lower()


def write_scope(settings: Settings) -> frozenset[str]:
    """Repositories the owner has authorised for general writes (allowlist + opt-in fixture)."""
    owner = settings.github_owner
    names: set[str] = set()
    if settings.fixture_mode_enabled:
        names.add(settings.fixture_full_name.lower())
    for entry in settings.write_allowlist:
        names.add(_normalize_repo(entry, owner))
    return frozenset(names)


def branch_push_allowlist_scope(settings: Settings) -> frozenset[str]:
    """Repositories explicitly listed for isolated `nexus/*` branch pushing."""
    owner = settings.github_owner
    names = set(write_scope(settings))
    for entry in settings.branch_push_allowlist:
        names.add(_normalize_repo(entry, owner))
    return frozenset(names)


def is_branch_push_allowed(settings: Settings, full_name: str,
                           repo: Repository | None = None) -> tuple[bool, str]:
    """Check whether isolated `nexus/*` feature-branch pushing is permitted for `full_name`."""
    key = full_name.strip().lower()
    if key.count("/") != 1:
        return False, "repository must be given as owner/name"
    owner = key.split("/", 1)[0]
    if owner != settings.github_owner.lower():
        return False, f"not owned by {settings.github_owner}"
    if not settings.branch_push_enabled:
        return False, "NEXUS_BRANCH_PUSH_ENABLED=false: branch pushing is disabled"
    if key == settings.daily_commit_full_name.lower():
        return False, "daily log repository uses an isolated append-only path"
    deny = {_normalize_repo(entry, settings.github_owner)
            for entry in settings.branch_push_denylist}
    if key in deny:
        return False, "repository is excluded by NEXUS_BRANCH_PUSH_DENYLIST"
    if repo is not None:
        if repo.is_fork:
            return False, "forked repositories are excluded from branch pushing"
        if repo.is_archived or repo.is_disabled or repo.access_status != "accessible":
            return False, "repository is archived, disabled or inaccessible"
        if repo.can_push is False:
            return False, "repository metadata does not permit push access"
    if settings.branch_push_scope == "off":
        return False, "NEXUS_BRANCH_PUSH_SCOPE=off: branch pushing is disabled"
    if settings.branch_push_scope == "allowlist":
        if key not in branch_push_allowlist_scope(settings):
            return False, ("not in branch-push allowlist (NEXUS_BRANCH_PUSH_ALLOWLIST / "
                           "NEXUS_WRITE_ALLOWLIST)")
        return True, "allowlist"
    if settings.branch_push_scope == "inventory":
        if repo is None:
            return False, "repository is not registered in the NEXUS inventory"
        return True, "inventory"
    return False, f"unrecognised branch_push_scope {settings.branch_push_scope!r}"


def scan_scope(settings: Settings) -> frozenset[str] | None:
    """Repositories authorised for future scans. None = unrestricted (when NEXUS_SCAN_ALLOWLIST
    is unset or `*`); empty frozenset = fail closed (when set empty)."""
    if "*" in settings.scan_allowlist:
        return None
    if settings.scan_allowlist or "NEXUS_SCAN_ALLOWLIST" in settings.env:
        owner = settings.github_owner
        return frozenset(_normalize_repo(entry, owner) for entry in settings.scan_allowlist)
    return None


def is_scan_allowed(settings: Settings, full_name: str) -> bool:
    scope = scan_scope(settings)
    if scope is None:
        return True
    return full_name.strip().lower() in scope


def _stricter(a: str, b: str) -> str:
    return a if PERMISSIONS.index(a) <= PERMISSIONS.index(b) else b


def _env_mode(settings: Settings, key: str, default: int) -> int:
    raw = (settings.env.get(key) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value in MODES else default


@dataclass
class OperationDecision:
    operation: str
    permission: str
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"permission": self.permission, "reasons": self.reasons}


@dataclass
class EffectivePolicy:
    full_name: str
    mode: int
    source: str  # repository | default | fixture
    global_mode: int
    write_authorized: bool
    operations: dict[str, OperationDecision]
    repair_categories: tuple[str, ...]
    max_risk: str
    max_files: int
    max_lines: int
    max_prs_per_day: int
    rollback: str
    branch_push_authorized: bool = False
    stored: dict[str, Any] | None = None

    @property
    def mode_name(self) -> str:
        return MODES[self.mode]

    def permission(self, op: str) -> str:
        return self.operations[op].permission

    def to_dict(self) -> dict[str, Any]:
        return {
            "full_name": self.full_name, "mode": self.mode, "mode_name": self.mode_name,
            "source": self.source, "global_mode": self.global_mode,
            "write_authorized": self.write_authorized,
            "operations": {k: v.to_dict() for k, v in self.operations.items()},
            "repair_categories": list(self.repair_categories), "max_risk": self.max_risk,
            "max_files": self.max_files, "max_lines": self.max_lines,
            "max_prs_per_day": self.max_prs_per_day, "rollback": self.rollback,
            "branch_push_authorized": self.branch_push_authorized,
            "policy": self.stored,
        }


def _policy_dict(row: RepositoryPolicy) -> dict[str, Any]:
    return {"mode": row.mode, "operations": dict(row.operations or {}),
            "repair_categories": row.repair_categories, "max_risk": row.max_risk,
            "max_files": row.max_files, "max_lines": row.max_lines,
            "max_prs_per_day": row.max_prs_per_day, "rollback": row.rollback,
            "allow_unprotected_default_branch": row.allow_unprotected_default_branch,
            "note": row.note,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "updated_by": row.updated_by}


class AutonomyPolicy:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    # ------------------------------------------------------------------ global settings
    def _state(self, s: Session) -> dict[str, str]:
        rows = s.scalars(select(SystemState).where(SystemState.key.in_(
            (K_GLOBAL, K_DEFAULT, K_OPS, K_BEFORE_KILL))))
        return {r.key: r.value for r in rows}

    def global_settings(self, s: Session | None = None) -> dict[str, Any]:
        if s is None:
            with self.db.session() as s2:
                return self.global_settings(s2)
        st = self._state(s)
        mode = int(st[K_GLOBAL]) if K_GLOBAL in st else _env_mode(
            self.settings, "NEXUS_AUTONOMY_MODE", 5)
        default = int(st[K_DEFAULT]) if K_DEFAULT in st else _env_mode(
            self.settings, "NEXUS_AUTONOMY_DEFAULT_MODE", 2)
        ops = json.loads(st[K_OPS]) if K_OPS in st else {}
        return {"mode": mode, "mode_name": MODES[mode], "default_mode": default,
                "default_mode_name": MODES[default], "operations": ops,
                "mode_before_kill": int(st[K_BEFORE_KILL]) if K_BEFORE_KILL in st else None,
                "stop": self.settings.stop_file.exists(),
                "source": "database" if K_GLOBAL in st else "environment"}

    @staticmethod
    def _put(s: Session, key: str, value: str | None) -> None:
        row = s.get(SystemState, key)
        if value is None:
            if row is not None:
                s.delete(row)
        elif row is None:
            s.add(SystemState(key=key, value=value))
        else:
            row.value = value

    @staticmethod
    def _reason(reason: str | None) -> str:
        text = (reason or "").strip()
        if len(text) < MIN_REASON:
            raise AutonomyError(f"a reason of at least {MIN_REASON} characters is required")
        return text[:500]

    @staticmethod
    def _ops(raw: dict[str, Any] | None, allowed: tuple[str, ...]) -> dict[str, str]:
        out: dict[str, str] = {}
        for op, perm in (raw or {}).items():
            if op not in allowed:
                raise AutonomyError(f"unknown operation {op!r}; one of {', '.join(allowed)}")
            if perm in (None, "", "inherit", "allow"):
                continue  # "allow" never loosens anything, so it is the same as inherit
            if perm not in ("deny", "approval"):
                raise AutonomyError(f"{op}: permission must be deny, approval or inherit")
            out[op] = str(perm)
        return out

    def set_global(self, actor: str, reason: str, *, mode: int | None = None,
                   default_mode: int | None = None,
                   operations: dict[str, Any] | None = None) -> dict[str, Any]:
        from nexus import audit

        why = self._reason(reason)
        for value in (mode, default_mode):
            if value is not None and value not in MODES:
                raise AutonomyError("mode must be 1 (observe) to 5 (full)")
        ops = self._ops(operations, OPERATIONS) if operations is not None else None
        with self.db.session() as s:
            before = self.global_settings(s)
            if mode is not None:
                self._put(s, K_GLOBAL, str(mode))
                if mode > 1:
                    self._put(s, K_BEFORE_KILL, None)
            elif K_GLOBAL not in self._state(s):
                self._put(s, K_GLOBAL, str(before["mode"]))  # freeze the env default
            if default_mode is not None:
                self._put(s, K_DEFAULT, str(default_mode))
            if ops is not None:
                self._put(s, K_OPS, json.dumps(ops, sort_keys=True))
            s.flush()
            after = self.global_settings(s)
            changes = {k: [before[k], after[k]] for k in ("mode", "default_mode", "operations")
                       if before[k] != after[k]}
            audit.append(s, actor, "autonomy.global_changed", None,
                         {"changes": changes, "reason": why})
        return after

    # ------------------------------------------------------------------ repository policies
    def set_repository(self, full_name: str, actor: str, reason: str, *,
                       fields: dict[str, Any]) -> dict[str, Any]:
        """Create or update a repository policy. `fields` holds only the keys being changed;
        a value of None resets that key to inherit."""
        from nexus import audit

        why = self._reason(reason)
        key = full_name.strip().lower()
        if key.count("/") != 1:
            raise AutonomyError("repository must be given as owner/name")
        clean = self._validate_fields(fields)
        with self.db.session() as s:
            row = s.get(RepositoryPolicy, key)
            created = row is None
            if row is None:
                row = RepositoryPolicy(full_name=key, operations={})
                s.add(row)
            before = {} if created else _policy_dict(row)
            for name, value in clean.items():
                setattr(row, name, value)
            row.updated_by = actor[:32]
            row.updated_at = datetime.now(UTC)
            s.flush()
            after = _policy_dict(row)
            changes = {k: [before.get(k), after[k]] for k in clean if before.get(k) != after[k]}
            audit.append(s, actor, "autonomy.repo_policy_changed", key,
                         {"changes": changes, "created": created, "reason": why})
        return self.effective(key).to_dict()

    def reset_repository(self, full_name: str, actor: str, reason: str) -> bool:
        from nexus import audit

        why = self._reason(reason)
        key = full_name.strip().lower()
        with self.db.session() as s:
            row = s.get(RepositoryPolicy, key)
            if row is None:
                return False
            before = _policy_dict(row)
            s.delete(row)
            audit.append(s, actor, "autonomy.repo_policy_reset", key,
                         {"before": before, "reason": why})
        return True

    def _validate_fields(self, fields: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, value in fields.items():
            if name == "mode":
                if value is not None and value not in MODES:
                    raise AutonomyError("mode must be 1..5 or inherit")
                out[name] = value
            elif name == "operations":
                out[name] = self._ops(value, REPO_OPERATIONS)
            elif name == "repair_categories":
                if value is not None:
                    bad = [c for c in value if c not in REPAIR_CATEGORIES]
                    if bad:
                        raise AutonomyError(f"unknown categories: {', '.join(map(str, bad))}")
                    value = sorted(set(value))
                out[name] = value
            elif name == "max_risk":
                if value is not None and value not in AUTO_RISKS:
                    raise AutonomyError("max_risk must be low or medium (high and critical "
                                        "always need a person)")
                out[name] = value
            elif name in ("max_files", "max_lines", "max_prs_per_day"):
                cap = {"max_files": HARD_MAX_FILES, "max_lines": HARD_MAX_LINES,
                       "max_prs_per_day": HARD_MAX_PRS}[name]
                if value is not None and (not isinstance(value, int) or not 0 <= value <= cap):
                    raise AutonomyError(f"{name} must be between 0 and {cap}")
                out[name] = value
            elif name == "rollback":
                if value is not None and value not in ROLLBACKS:
                    raise AutonomyError(f"rollback must be one of {', '.join(ROLLBACKS)}")
                out[name] = value
            elif name == "allow_unprotected_default_branch":
                if value is not None and not isinstance(value, bool):
                    raise AutonomyError("allow_unprotected_default_branch must be a bool or null")
                out[name] = value
            elif name == "note":
                out[name] = (str(value)[:300] if value else None)
            else:
                raise AutonomyError(f"unknown policy field {name!r}")
        return out

    # ------------------------------------------------------------------ evaluation
    def effective(self, full_name: str) -> EffectivePolicy:
        with self.db.session() as s:
            g = self.global_settings(s)
            key = full_name.strip().lower()
            row = s.get(RepositoryPolicy, key)
            repo = s.scalars(select(Repository).where(
                func.lower(Repository.full_name) == key)).first()
            return self._evaluate(key, g, row, repo)

    def chat_analysis_allowed(self, full_name: str) -> bool:
        """May a chat answer discuss this repository's records with an AI model?

        The owner's `ai_analysis` setting decides, exactly as for the agents, with one difference:
        emergency STOP does not count, because STOP pauses actions and an answer is not one.
        Used for chat answers only; everything that acts goes through `require`."""
        with self.db.session() as s:
            g = {**self.global_settings(s), "stop": False}
            key = full_name.strip().lower()
            row = s.get(RepositoryPolicy, key)
            repo = s.scalars(select(Repository).where(
                func.lower(Repository.full_name) == key)).first()
            return self._evaluate(key, g, row, repo).permission("ai_analysis") == "allow"

    def effective_all(self) -> list[EffectivePolicy]:
        with self.db.session() as s:
            g = self.global_settings(s)
            rows = {r.full_name: r for r in s.scalars(select(RepositoryPolicy))}
            repos = list(s.scalars(select(Repository).order_by(Repository.full_name)))
            out = [self._evaluate(r.full_name.lower(), g, rows.pop(r.full_name.lower(), None), r)
                   for r in repos]
            out += [self._evaluate(k, g, row, None) for k, row in sorted(rows.items())]
            return out

    def global_operation(self, op: str) -> OperationDecision:
        """Permission for work that belongs to no repository (create_repo, idea generation)."""
        g = self.global_settings()
        perm = MODE_DEFAULTS[g["mode"]][op]
        reasons = [f"global limit is mode {g['mode']} ({g['mode_name']}): {perm}"]
        override = g["operations"].get(op)
        if override:
            perm = _stricter(perm, override)
            reasons.append(f"global override: {override}")
        if g["stop"]:
            perm = "deny"
            reasons.append("emergency stop is active")
        if op == "create_repo" and perm == "allow":
            perm = "approval"
            reasons.append("new repositories always need a person's approval")
        return OperationDecision(op, perm, reasons)

    def _evaluate(self, key: str, g: dict[str, Any], row: RepositoryPolicy | None,
                  repo: Repository | None) -> EffectivePolicy:
        fixture = key == self.settings.fixture_full_name.lower()
        fixture_active = fixture and self.settings.fixture_mode_enabled
        if row is not None and row.mode is not None:
            wanted, source = row.mode, "repository"
        elif fixture_active:
            wanted, source = 5, "fixture"
        else:
            wanted, source = g["default_mode"], "default"
        mode = min(wanted, g["mode"])
        scope = write_scope(self.settings)
        authorized = key in scope
        owner_ok = key.split("/", 1)[0] == self.settings.github_owner.lower()
        branch_ok, branch_why = is_branch_push_allowed(self.settings, key, repo)
        pr_authorized = owner_ok and (authorized or branch_ok)
        repo_ops = dict(row.operations or {}) if row is not None else {}
        ops: dict[str, OperationDecision] = {}
        for op in REPO_OPERATIONS:
            perm = MODE_DEFAULTS[mode][op]
            reasons = [f"mode {mode} ({MODES[mode]}): {perm}"]
            if mode < wanted:
                reasons.append(f"capped by the global limit (mode {g['mode']})")
            limits: list[tuple[str, str]] = []
            if g["operations"].get(op):
                limits.append((g["operations"][op], f"global override: {g['operations'][op]}"))
            if repo_ops.get(op):
                limits.append((repo_ops[op], f"repository override: {repo_ops[op]}"))
            if g["stop"]:
                limits.append(("deny", "emergency stop is active"))
            if op == "scan" and not is_scan_allowed(self.settings, key):
                limits.append(("deny", "hard rule: not in the scan allowlist "
                                       "(NEXUS_SCAN_ALLOWLIST)"))
            if op in ("propose_patch", "branch_push", "open_pr", "merge") and repo is not None and (
                    repo.is_archived or repo.is_disabled or repo.access_status != "accessible"):
                limits.append(("deny", "repository is archived, disabled or inaccessible"))
            if op == "branch_push" and key == self.settings.self_full_name.lower():
                limits.append(("approval", "hard rule: a change to NEXUS itself is never pushed "
                                           "without a person's approval"))
            if op == "branch_push" and not branch_ok:
                limits.append(("deny", f"hard rule: {branch_why}"))
            if op in ("open_pr", "merge"):
                if not owner_ok:
                    limits.append(("deny", f"not owned by {self.settings.github_owner}"))
                if not pr_authorized:
                    limits.append(("deny", "hard rule: not in the write allowlist "
                                           "(NEXUS_WRITE_ALLOWLIST)"))
            if op == "open_pr":
                if not fixture_active:
                    limits.append(("approval", "hard rule: pull requests on a real repository "
                                               "always need a person's approval"))
                if not self.settings.auto_open_pr:
                    limits.append(("approval", "NEXUS_AUTO_OPEN_PR=false: pull requests need "
                                               "approval"))
            if op == "merge":
                if not fixture_active:
                    limits.append(("approval", "hard rule: a real repository is never merged "
                                               "without a person's approval"))
                if not self.settings.auto_merge:
                    limits.append(("approval", "NEXUS_AUTO_MERGE=false: merges need approval"))
            for limit, why in limits:
                tighter = _stricter(perm, limit)
                if tighter != perm or why.startswith("hard rule"):
                    reasons.append(why)
                perm = tighter
            ops[op] = OperationDecision(op, perm, reasons)

        def pick(name: str) -> Any:
            value = getattr(row, name) if row is not None else None
            return DEFAULT_LIMITS[name] if value is None else value

        cats = row.repair_categories if row is not None and row.repair_categories is not None \
            else list(DEFAULT_REPAIR_CATEGORIES)
        return EffectivePolicy(
            full_name=key, mode=mode, source=source, global_mode=g["mode"],
            write_authorized=authorized and owner_ok, operations=ops,
            repair_categories=tuple(cats), max_risk=str(pick("max_risk")),
            max_files=int(pick("max_files")), max_lines=int(pick("max_lines")),
            max_prs_per_day=int(pick("max_prs_per_day")), rollback=str(pick("rollback")),
            branch_push_authorized=branch_ok and owner_ok,
            stored=_policy_dict(row) if row is not None else None)

    # ------------------------------------------------------------------ enforcement
    def approved(
        self,
        kind: str,
        full_name: str,
        pin: str | None,
        *,
        branch: str | None = None,
        commit_sha: str | None = None,
        parent_sha: str | None = None,
        base_sha: str | None = None,
        diff_hash: str | None = None,
        claimed_approval_id: int | None = None,
    ) -> Approval | None:
        """An approved (or currently claimed-for-execution), unexpired approval for this change."""
        if not pin:
            return None
        now = datetime.now(UTC)
        with self.db.session() as s:
            if claimed_approval_id is not None:
                row = s.scalars(select(Approval).where(
                    Approval.id == claimed_approval_id,
                    Approval.kind == kind,
                    Approval.repository == full_name.lower(),
                    Approval.pin == pin,
                    Approval.status == "executing",
                    Approval.decided_by.is_not(None),
                    func.length(func.trim(Approval.decided_by, UNICODE_WHITESPACE_STR)) > 0,
                    Approval.decided_at.is_not(None),
                )).first()
                if row is None or not is_valid_actor_identifier(row.decided_by) \
                        or not is_valid_canonical_timestamp(row.decided_at) \
                        or not is_valid_canonical_timestamp(row.claimed_at):
                    return None
                intents = list(s.scalars(select(OperationIntent).where(
                    OperationIntent.approval_id == row.id,
                ).order_by(OperationIntent.id.desc())))
                if any(
                    it.status in ("pending", "succeeded", "uncertain", "reconciliation_required")
                    for it in intents
                ):
                    return None
                executing_intents = [it for it in intents if it.status == "executing"]
                if len(executing_intents) != 1:
                    return None
                intent = executing_intents[0]
                if intent.kind != kind or intent.repository.strip().lower() != full_name.lower():
                    return None
                if kind in ("branch_push", "open_pr", "merge"):
                    if intent.job_id != row.subject_id:
                        return None
                    intent_checks = [
                        (intent.branch, row.branch),
                        (intent.parent_sha, row.parent_sha),
                        (intent.base_sha, row.base_sha),
                        (intent.diff_hash, row.diff_hash),
                    ]
                    if kind == "branch_push":
                        if row.commit_sha is not None:
                            return None
                    else:
                        intent_checks.append((intent.commit_sha, row.commit_sha))
                    if any(exp != act for exp, act in intent_checks):
                        return None
                elif kind == "create_repo":
                    payload = dict(intent.payload or {})
                    if payload.get("idea_id") != row.subject_id or payload.get("name") != pin:
                        return None
            else:
                row = s.scalars(select(Approval).where(
                    Approval.kind == kind,
                    Approval.repository == full_name.lower(),
                    Approval.pin == pin,
                    Approval.status == "approved",
                    Approval.decided_by.is_not(None),
                    func.length(func.trim(Approval.decided_by, UNICODE_WHITESPACE_STR)) > 0,
                    Approval.decided_at.is_not(None),
                ).order_by(Approval.id.desc())).first()
                if row is not None and (
                    not is_valid_actor_identifier(row.decided_by)
                    or not is_valid_canonical_timestamp(row.decided_at)
                ):
                    return None
            expires = parse_canonical_timestamp(row.expires_at) if row is not None else None
            if row is None or expires is None or expires < now:
                return None
            checks = (
                (row.branch, branch),
                (row.commit_sha, commit_sha),
                (row.parent_sha, parent_sha),
                (row.base_sha, base_sha),
                (row.diff_hash, diff_hash),
            )
            if any(
                (expected is not None and actual != expected)
                or (actual is not None and expected != actual)
                for expected, actual in checks
            ):
                return None
            s.expunge(row)
            return row

    def require(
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
        """Raise PolicyViolation unless `op` may run now on `full_name` (with an approval pinned
        to `pin` and bound metadata where the policy asks for one)."""
        from nexus.core.policy.write_policy import PolicyViolation

        decision = (self.global_operation(op) if op == "create_repo"
                    else self.effective(full_name).operations[op])
        if decision.permission == "deny":
            raise PolicyViolation(f"{op} on {full_name} is not permitted: "
                                  + "; ".join(decision.reasons[-2:]))
        if decision.permission == "approval":
            if require_claimed_approval and claimed_approval_id is None:
                raise PolicyViolation(
                    f"{op} on {full_name} requires an atomically claimed approval "
                    "and active OperationIntent"
                )
            if self.approved(
                op, full_name, pin, branch=branch, commit_sha=commit_sha,
                parent_sha=parent_sha, base_sha=base_sha, diff_hash=diff_hash,
                claimed_approval_id=claimed_approval_id,
            ) is None:
                raise PolicyViolation(f"{op} on {full_name} needs a person's approval "
                                      "(none approved for this exact change)")
        elif claimed_approval_id is not None and self.approved(
            op, full_name, pin, branch=branch, commit_sha=commit_sha,
            parent_sha=parent_sha, base_sha=base_sha, diff_hash=diff_hash,
            claimed_approval_id=claimed_approval_id,
        ) is None:
            raise PolicyViolation(f"{op} claim #{claimed_approval_id} on {full_name} is invalid")
        return decision

    def prs_today(self, full_name: str) -> int:
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        with self.db.session() as s:
            return int(s.scalar(select(func.count(AuditLog.id)).where(
                AuditLog.action == "github.pr_opened", AuditLog.created_at >= since,
                func.lower(AuditLog.target) == full_name.lower())) or 0)

    def decide_branch_push(
        self, full_name: str, *, category: str, risk_tier: str, files: int, lines: int
    ) -> OperationDecision:
        """May a verified patch push to a remote feature branch without a person?

        Returns allow | approval | deny. Enforces configured max_risk, max_files, and max_lines
        limits so a medium/high-risk or oversized patch never bypasses a low-risk automatic limit.
        (Category gating for automatic PRs remains in `decide_publish()` so low-risk improvement
        branches can still be staged for human PR approval.)
        """
        _ = category
        pol = self.effective(full_name)
        base = pol.operations["branch_push"]
        if base.permission == "deny":
            return OperationDecision("branch_push", "deny", list(base.reasons))
        reasons = list(base.reasons)
        perm = base.permission
        if risk_tier not in TIERS or risk_tier == "critical":
            return OperationDecision("branch_push", "deny", [*reasons, f"risk {risk_tier}"])
        if perm == "allow":
            checks = [
                (
                    TIERS.index(risk_tier) > TIERS.index(pol.max_risk),
                    f"risk {risk_tier} is above the automatic limit ({pol.max_risk}); "
                    "one-time approval required for remote branch push",
                ),
                (
                    files > pol.max_files,
                    f"{files} files changed (limit {pol.max_files}); "
                    "one-time approval required for remote branch push",
                ),
                (
                    lines > pol.max_lines,
                    f"{lines} lines changed (limit {pol.max_lines}); "
                    "one-time approval required for remote branch push",
                ),
            ]
            failed = [why for bad, why in checks if bad]
            if failed:
                perm = "approval"
                reasons += failed
        return OperationDecision("branch_push", perm, reasons)

    def decide_publish(self, full_name: str, *, category: str, risk_tier: str, files: int,
                       lines: int) -> OperationDecision:
        """May a verified patch become a pull request without a person? allow | approval | deny.
        """
        pol = self.effective(full_name)
        base = pol.operations["open_pr"]
        if base.permission == "deny":
            return OperationDecision("open_pr", "deny", list(base.reasons))
        reasons = list(base.reasons)
        perm = base.permission
        if risk_tier not in TIERS or risk_tier == "critical":
            return OperationDecision("open_pr", "deny", [*reasons, f"risk {risk_tier}"])
        if perm == "allow":
            checks = [
                (category not in pol.repair_categories,
                 f"category {category!r} is not approved for automatic repair "
                 f"({', '.join(pol.repair_categories) or 'none'})"),
                (TIERS.index(risk_tier) > TIERS.index(pol.max_risk),
                 f"risk {risk_tier} is above the automatic limit ({pol.max_risk})"),
                (files > pol.max_files, f"{files} files changed (limit {pol.max_files})"),
                (lines > pol.max_lines, f"{lines} lines changed (limit {pol.max_lines})"),
                (self.prs_today(full_name) >= pol.max_prs_per_day,
                 f"daily pull-request limit for this repository reached "
                 f"({pol.max_prs_per_day})"),
            ]
            failed = [why for bad, why in checks if bad]
            if failed:
                perm = "approval"
                reasons += failed
        return OperationDecision("open_pr", perm, reasons)

    def decide_merge(self, full_name: str, risk_tier: str) -> OperationDecision:
        pol = self.effective(full_name)
        base = pol.operations["merge"]
        reasons = list(base.reasons)
        if base.permission == "deny":
            return OperationDecision("merge", "deny", reasons)
        if risk_tier == "critical" or risk_tier not in TIERS:
            return OperationDecision("merge", "deny", [*reasons, f"risk {risk_tier}"])
        if base.permission == "allow" and risk_tier != "low":
            return OperationDecision("merge", "approval",
                                     [*reasons, f"risk {risk_tier}: only low risk merges "
                                                "automatically"])
        return OperationDecision("merge", base.permission, reasons)
