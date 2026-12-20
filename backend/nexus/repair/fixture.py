"""The dedicated private sandbox repository used to prove autonomous repair end to end.

Nothing here touches the owner's existing repositories: the fixture is created by NEXUS, is
private, and seeding a known defect onto its default branch is its whole purpose.
"""

from __future__ import annotations

from sqlalchemy import select

from nexus.config import Settings
from nexus.core.policy import PolicyViolation
from nexus.db.models import Repository, ScanFinding
from nexus.db.session import Database
from nexus.github.client import GitHubClient
from nexus.github.writer import GitHubWriter

README = """# nexus-sandbox-fixture

Private test repository owned by NEXUS AI. NEXUS seeds known defects here and proves that it can
detect, fix, verify and merge them safely. Do not put real code in this repository.
"""

DEFECT_FILES: dict[str, str] = {
    "README.md": README,
    "requirements.txt": "# no third-party runtime dependencies\n",
    "pytest.ini": "[pytest]\npythonpath = .\ntestpaths = tests\n",
    "calc/__init__.py": "",
    "calc/stats.py": (
        '"""Small statistics helpers."""\n\n\n'
        "def average(values: list[float]) -> float:\n"
        '    """Arithmetic mean; 0.0 for an empty list."""\n'
        "    if not values:\n"
        "        return 0.0\n"
        "    total = sum(values)\n"
        "    return totl / len(values)\n"
    ),
    "tests/__init__.py": "",
    "tests/test_stats.py": (
        "from calc.stats import average\n\n\n"
        "def test_average() -> None:\n"
        "    assert average([1, 2, 3]) == 2\n\n\n"
        "def test_average_empty() -> None:\n"
        "    assert average([]) == 0.0\n"
    ),
}


async def ensure_fixture(writer: GitHubWriter, reader: GitHubClient,
                         settings: Settings) -> bool:
    """Create the private fixture if it does not exist. Returns True when newly created."""
    if not settings.fixture_mode_enabled:
        raise PolicyViolation(
            "production fixture writes are disabled (NEXUS_FIXTURE_MODE_ENABLED=false)"
        )
    existing = await reader.get_json(f"/repos/{settings.fixture_full_name}", allow=(404,))
    if existing is not None:
        if not existing.get("private"):
            raise RuntimeError("fixture repository exists but is public; refusing to use it")
        return False
    await writer.create_private_repository(
        settings.fixture_repo, "NEXUS AI sandbox fixture for autonomous repair tests (private)")
    return True


async def seed_defect(writer: GitHubWriter, settings: Settings, branch: str = "main") -> str:
    """Commit the known defect onto the fixture's default branch. Returns the new head SHA."""
    if not settings.fixture_mode_enabled:
        raise PolicyViolation(
            "production fixture writes are disabled (NEXUS_FIXTURE_MODE_ENABLED=false)"
        )
    full = settings.fixture_full_name
    head = None
    for _ in range(10):
        head = await writer.ref_sha(full, branch)
        if head:
            break
    if not head:
        raise RuntimeError("fixture default branch not found")
    commit = await writer.commit_files(full, branch, branch, head, dict(DEFECT_FILES),
                                       "test: seed known defect for NEXUS repair E2E")
    return commit.sha


_CATEGORY_PRIORITY = {
    "secret": 0,
    "security": 1,
    "test": 2,
    "build": 2,
    "type": 2,
    "runtime": 2,
    "dependency": 3,
    "migration": 3,
    "performance": 4,
    "accessibility": 4,
    "lint": 5,
    "documentation": 6,
}
_SEV_PRIORITY = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_CONF_PRIORITY = {"confirmed": 0, "probable": 1, "smell": 2, "info": 3}


def finding_priority_key(row: ScanFinding) -> tuple[int, int, int, int]:
    """Defect-first ordering: secrets/security > functional bugs > deps > perf/a11y > lint."""
    cat_rank = _CATEGORY_PRIORITY.get((row.category or "").lower(), 5)
    sev_rank = _SEV_PRIORITY.get((row.severity or "").lower(), 9)
    conf_rank = _CONF_PRIORITY.get((row.confidence or "").lower(), 9)
    # Critical/high security vulnerabilities & exposed secrets always outrank non-security bugs.
    if cat_rank <= 1 and sev_rank <= 1:
        bucket = cat_rank
    elif sev_rank == 0:
        bucket = 1
    else:
        bucket = cat_rank + 1
    return (bucket, sev_rank, conf_rank, row.id)


def next_fixable(db: Database, full_name: str) -> int | None:
    """The most important open finding worth a repair attempt now. Skips findings that already
    have a change in flight, a proposal or a block for the same commit, two failed attempts on
    the same commit, or a recent rejection by the owner (no duplicate fixes, no nagging)."""
    from nexus.autonomy.approvals import recently_rejected
    from nexus.db.models import RepairJob, RepositoryScan
    from nexus.intelligence.scan_service import open_findings

    candidates = sorted(open_findings(db, full_name, "probable"), key=finding_priority_key)
    for row in candidates:
        if row.status != "open":
            continue
        if recently_rejected(db, "open_pr", full_name, row.fingerprint):
            continue
        with db.session() as s:
            head = s.scalar(select(RepositoryScan.head_sha).where(
                RepositoryScan.id == row.scan_id))
            jobs = list(s.scalars(select(RepairJob.status).join(
                ScanFinding, RepairJob.finding_id == ScanFinding.id).where(
                ScanFinding.repository_id == row.repository_id,
                ScanFinding.fingerprint == row.fingerprint, RepairJob.base_sha == head)))
        if any(j in ("proposed", "awaiting_approval", "pr_opened", "blocked") for j in jobs) \
                or sum(j in ("failed", "rolled_back") for j in jobs) >= 2:
            continue
        return row.id
    return None


def fixture_in_inventory(db: Database, full_name: str) -> bool:
    with db.session() as s:
        return s.scalars(select(Repository.id).where(
            Repository.full_name == full_name)).first() is not None


def finding_status(db: Database, finding_id: int) -> str | None:
    with db.session() as s:
        row = s.get(ScanFinding, finding_id)
        return row.status if row else None
