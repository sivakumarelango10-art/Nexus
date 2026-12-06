"""The dedicated private sandbox repository used to prove autonomous repair end to end.

Nothing here touches the owner's existing repositories: the fixture is created by NEXUS, is
private, and seeding a known defect onto its default branch is its whole purpose.
"""

from __future__ import annotations

from sqlalchemy import select

from nexus.config import Settings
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


def next_fixable(db: Database, full_name: str) -> int | None:
    from nexus.intelligence.scan_service import open_findings

    rows = open_findings(db, full_name, "probable")
    return rows[0].id if rows else None


def fixture_in_inventory(db: Database, full_name: str) -> bool:
    with db.session() as s:
        return s.scalars(select(Repository.id).where(
            Repository.full_name == full_name)).first() is not None


def finding_status(db: Database, finding_id: int) -> str | None:
    with db.session() as s:
        row = s.get(ScanFinding, finding_id)
        return row.status if row else None
