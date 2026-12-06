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


# --- Regression cases modelled on the owner's real portfolio (no descriptions/topics) -----


def test_camel_case_name_reveals_ai() -> None:
    # MaamAI: Python 57 % + TypeScript 40 %, no description
    c = categorize(snap(name="MaamAI", language="Python"), {"Python": 57, "TypeScript": 40})
    assert c.value == "ai_application"
    assert c.confidence <= 0.5  # name-only evidence stays low confidence


def test_markup_does_not_drown_python_backend() -> None:
    # StoreFlow-like: Python 74 %, TypeScript 25 %, a little HTML/CSS
    c = categorize(snap(name="StoreFlow", language="Python"),
                   {"Python": 74, "TypeScript": 25, "HTML": 1})
    assert c.value != "web_application" or c.confidence < 0.5
    c2 = categorize(snap(name="StoreFlow", language="Python"),
                    {"Python": 74, "TypeScript": 25}, ["dep:fastapi", "dep:sqlalchemy"])
    assert c2.value == "backend_system"


def test_ai_dependency_outranks_nextjs_frontend() -> None:
    signals = ["dep:next", "dep:react", "dep:tailwindcss", "dep:openai"]
    c = categorize(snap(name="theervu", language="TypeScript"), {"TypeScript": 95}, signals)
    assert c.value == "ai_application"
    assert c.confidence >= 0.6
    assert "dep:openai" in c.reasons


def test_three_d_dependencies_win() -> None:
    signals = ["dep:next", "dep:react", "dep:three", "dep:@react-three/fiber", "file:glb"]
    c = categorize(snap(name="hydrotwin", language="TypeScript"), {"TypeScript": 92}, signals)
    assert c.value == "three_d_application"


def test_java_spring_is_backend() -> None:
    c = categorize(snap(name="smart-travel", language="Java"),
                   {"Java": 68, "TypeScript": 30}, ["dep:spring-boot", "dep:react"])
    assert c.value == "backend_system"


def test_plain_nextjs_site_stays_web() -> None:
    c = categorize(snap(name="restaurant", language="TypeScript"), {"TypeScript": 94},
                   ["dep:next", "dep:react", "dep:tailwindcss"])
    assert c.value == "web_application"
    assert c.confidence >= 0.6


def test_static_html_site_is_web() -> None:
    c = categorize(snap(name="tamizharasi", language="HTML"), {"HTML": 100})
    assert c.value == "web_application"


def test_name_with_3d_suffix() -> None:
    c = categorize(snap(name="Hermes3D", language="TypeScript"), {"TypeScript": 93})
    assert c.value == "three_d_application"


def test_single_weak_ai_dependency_does_not_override() -> None:
    # tiktoken alone (weight 3) is not enough specialised evidence to beat a clear web app
    c = categorize(snap(name="shop", language="TypeScript"), {"TypeScript": 98},
                   ["dep:next", "dep:react", "dep:tiktoken"])
    assert c.value == "web_application"


def test_single_plain_three_does_not_override_spring_backend() -> None:
    # smart-travel: Spring Boot + React with a lone `three` dependency
    c = categorize(snap(name="smart-travel", language="Java"), {"Java": 68, "TypeScript": 30},
                   ["dep:spring-boot", "dep:react", "dep:vite", "dep:three"])
    assert c.value == "backend_system"
    assert "three_d_application" in c.tags


def test_multi_stack_repo_gets_secondary_tags() -> None:
    # AgentHQ: R3F frontend + FastAPI backend
    c = categorize(snap(name="AgentHQ", language="Python"), {"Python": 82, "TypeScript": 9},
                   ["dep:@react-three/fiber", "dep:@react-three/drei", "dep:three",
                    "dep:fastapi", "dep:uvicorn", "dep:sqlalchemy", "dep:react"])
    assert c.value == "three_d_application"
    assert "backend_system" in c.tags


def test_mcp_counts_as_ai_evidence() -> None:
    c = categorize(snap(name="tooling", language="Python"), {"Python": 100},
                   ["dep:@modelcontextprotocol/sdk"])
    assert c.value == "ai_application"


def test_tags_never_repeat_primary() -> None:
    c = categorize(snap(name="restaurant", language="TypeScript"), {"TypeScript": 94},
                   ["dep:next", "dep:react"])
    assert c.value not in c.tags
