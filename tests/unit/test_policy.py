from pathlib import Path

import pytest

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import FileChange, PolicyViolation, WritePolicy, classify_changes
from nexus.db.session import Database

OWNER = "octo"


def make(tmp_path: Path, db: Database, **env: str) -> WritePolicy:
    base = {"NEXUS_GITHUB_OWNER": OWNER, "NEXUS_DATA_DIR": str(tmp_path),
            "NEXUS_WRITE_ALLOWLIST": "", "NEXUS_MAX_PRS_PER_DAY": "2",
            "NEXUS_MAX_NEW_REPOS_PER_WEEK": "1", "NEXUS_AUTO_MERGE": "true",
            "NEXUS_FIXTURE_MODE_ENABLED": "true", "NEXUS_BRANCH_PUSH_ENABLED": "true"}
    return WritePolicy(Settings.load(env={**base, **env}, root=tmp_path), db)


def test_only_fixture_and_allowlist_are_writable(tmp_path: Path, db: Database) -> None:
    default_pol = WritePolicy(
        Settings.load(env={"NEXUS_GITHUB_OWNER": OWNER, "NEXUS_DATA_DIR": str(tmp_path)},
                      root=tmp_path), db)
    assert default_pol.write_scope() == frozenset()
    with pytest.raises(PolicyViolation):
        default_pol.check_repo(f"{OWNER}/nexus-sandbox-fixture")

    policy = make(tmp_path, db, NEXUS_WRITE_ALLOWLIST="demo, octo/other")
    policy.check_repo(f"{OWNER}/nexus-sandbox-fixture")
    policy.check_repo(f"{OWNER}/demo")
    policy.check_repo(f"{OWNER}/Other")
    for bad in (f"{OWNER}/existing-prod", "someone/demo"):
        with pytest.raises(PolicyViolation):
            policy.check_repo(bad)


def test_stop_file_blocks_every_side_effect(tmp_path: Path, db: Database) -> None:
    policy = make(tmp_path, db)
    policy.settings.stop_file.write_text("stop", encoding="utf-8")
    with pytest.raises(PolicyViolation, match="emergency stop"):
        policy.check_repo(f"{OWNER}/nexus-sandbox-fixture")
    with pytest.raises(PolicyViolation):
        policy.check_new_repo("idea", private=True)


@pytest.mark.parametrize("branch", ["main", "feature/x", "nexus/", "nexus/../main", "nexus/a b",
                                    "nexus/x.lock", "NEXUS/x"])
def test_bad_branch_names_refused(tmp_path: Path, db: Database, branch: str) -> None:
    with pytest.raises(PolicyViolation):
        make(tmp_path, db).check_branch(branch, "main")


def test_good_branch_and_default_branch_guard(tmp_path: Path, db: Database) -> None:
    policy = make(tmp_path, db)
    policy.check_branch("nexus/fix/ruff-f821-1a2b", "main")
    with pytest.raises(PolicyViolation):
        policy.check_branch("nexus/main", "nexus/main")


def test_pr_and_repo_budgets(tmp_path: Path, db: Database) -> None:
    policy = make(tmp_path, db)
    policy.check_pr_budget()
    with db.session() as s:
        audit.append(s, "t", "github.pr_opened", "x", {})
        audit.append(s, "t", "github.pr_opened", "x", {})
    with pytest.raises(PolicyViolation, match="daily PR cap"):
        policy.check_pr_budget()
    policy.check_new_repo("idea-one", private=True)
    with pytest.raises(PolicyViolation, match="private"):
        policy.check_new_repo("idea-one", private=False)
    with db.session() as s:
        audit.append(s, "t", "github.repo_created", "x", {})
    with pytest.raises(PolicyViolation, match="weekly"):
        policy.check_new_repo("idea-two", private=True)
    policy.check_new_repo("nexus-sandbox-fixture", private=True)  # fixture is exempt


def test_auto_merge_switch(tmp_path: Path, db: Database) -> None:
    # NEXUS_AUTO_MERGE=false turns every automatic merge into one that needs an approval
    with pytest.raises(PolicyViolation, match="approval"):
        make(tmp_path, db, NEXUS_AUTO_MERGE="false").check_merge_allowed(
            f"{OWNER}/nexus-sandbox-fixture", "a" * 40)


def test_risk_tiers() -> None:
    assert classify_changes([FileChange("src/utils.py", 2, 1)]).tier == "low"
    assert classify_changes([FileChange("package.json", 1, 1)]).tier == "medium"
    assert classify_changes([FileChange("src/auth/login.ts", 1, 1)]).tier == "high"
    assert classify_changes([FileChange("app/payments.py", 1, 0)]).tier == "high"
    assert classify_changes([FileChange("db/migrations/001.sql", 3, 0)]).tier == "high"
    assert classify_changes([FileChange(".github/workflows/ci.yml", 1, 0)]).tier == "critical"
    assert classify_changes([FileChange(".env", 1, 0)]).tier == "critical"
    assert classify_changes([FileChange(".env.example", 1, 0)]).tier == "low"  # template only
    assert classify_changes([FileChange("config/.env.production", 1, 0)]).tier == "critical"
    assert classify_changes([FileChange("../etc/passwd", 1, 0)]).tier == "critical"
    assert classify_changes([]).tier == "critical"
    assert classify_changes([FileChange("a.py", 50, 30)]).tier == "medium"
    assert classify_changes([FileChange(f"f{i}.py", 1, 0) for i in range(12)]).tier == "high"
    assert classify_changes([FileChange("old.py", 0, 5, deleted=True)]).tier == "medium"
    assert not classify_changes([FileChange("x/token_store.py", 1, 0)]).auto_mergeable
