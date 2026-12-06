from dataclasses import replace
from datetime import UTC, datetime

from nexus.github.discovery import RepoSnapshot
from nexus.intelligence.categorize import categorize, classify_operational
from tests.conftest import OWNER, repo_json

NOW = datetime(2026, 12, 6, tzinfo=UTC)


def snap(**kw) -> RepoSnapshot:  # type: ignore[no-untyped-def]
    name = kw.pop("name", "proj")
    return RepoSnapshot.from_api(repo_json(name, rid=kw.pop("rid", 1), **kw))


def test_ai_project_detected() -> None:
    c = categorize(snap(name="agent-sinc", description="LLM agents with Ollama", topics=["rag"]))
    assert c.value == "ai_application"
    assert c.reasons


def test_web_project_detected_from_keywords_and_language() -> None:
    c = categorize(snap(name="storeside", language="TypeScript",
                        description="Next.js ecommerce storefront"))
    assert c.value == "web_application"


def test_three_d_project() -> None:
    c = categorize(snap(name="hydrotwin", language="JavaScript",
                        description="3D digital twin with three.js and WebGL"))
    assert c.value == "three_d_application"


def test_unknown_when_no_signals() -> None:
    c = categorize(snap(name="zzz", language=None, description=None))
    assert c.value == "unknown"
    assert c.confidence == 0.0


def test_language_breakdown_contributes() -> None:
    c = categorize(snap(name="zzz", language=None), {"Dart": 9000, "Kotlin": 1000})
    assert c.value == "mobile_application"


def test_operational_archived_beats_everything() -> None:
    assert classify_operational(snap(archived=True), OWNER, NOW).value == "archived"


def test_operational_unknown_permission_is_read_only() -> None:
    assert classify_operational(snap(push=None), OWNER, NOW).value == "read_only"


def test_operational_no_push_is_read_only() -> None:
    assert classify_operational(snap(push=False), OWNER, NOW).value == "read_only"


def test_operational_other_owner_is_restricted() -> None:
    s = snap(owner="someone-else")
    assert classify_operational(s, OWNER, NOW).value == "restricted"


def test_operational_fork_is_restricted() -> None:
    assert classify_operational(snap(fork=True), OWNER, NOW).value == "restricted"


def test_operational_homepage_is_production() -> None:
    s = snap(homepage="https://example.test")
    assert classify_operational(s, OWNER, NOW).value == "stable_production"


def test_operational_recent_push_is_active() -> None:
    s = snap(pushed_at="2026-11-20T00:00:00Z")
    assert classify_operational(s, OWNER, NOW).value == "active_development"


def test_operational_old_push_is_experimental() -> None:
    s = snap(pushed_at="2025-01-01T00:00:00Z")
    assert classify_operational(s, OWNER, NOW).value == "experimental"


def test_operational_nexus_created_topic() -> None:
    s = replace(snap(), topics=["nexus-created"])
    assert classify_operational(s, OWNER, NOW).value == "nexus_created"
