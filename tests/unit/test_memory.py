"""Long-term memory: storage, dedupe, secrets, supersede/correct/forget, ranking, agent hooks."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from nexus import audit
from nexus.agents.messages import (
    ArchitectureProfile,
    DevOpsReport,
    FindingRef,
    PatchProposal,
    RepairStarted,
    ReviewCheck,
    ReviewVerdict,
    ScanReport,
    VerificationReport,
)
from nexus.config import Settings
from nexus.db.models import AuditLog, MemoryEntry
from nexus.db.session import Database
from nexus.memory import embeddings, service
from nexus.memory.service import (
    MemoryError,
    SecretRefused,
    contains_secret,
    correct,
    failed_solutions,
    forget,
    forget_repository,
    recall,
    recall_for_agents,
    reindex,
    remember,
    remember_goal,
    stats,
)
from tests.unit.test_repair import FIXTURE, seed_db, settings_for

# captured at import, before the conftest guard replaces it for every test
ORIGINAL_EMBED = embeddings.OllamaEmbedder.embed
REPO = "owner/alpha"
OTHER = "owner/beta"


class FakeEmbedder:
    """Deterministic bag-of-words vectors: shared words → similar vectors."""

    model = "fake-embed"

    def __init__(self) -> None:
        self.calls = 0
        self.down = False

    def embed(self, texts: list[str], *, query: bool) -> list[list[float]] | None:
        self.calls += 1
        if self.down:
            return None
        out = []
        for text in texts:
            vec = [0.0] * 64
            for word in service._tokens(text):  # noqa: SLF001 - same tokeniser on purpose
                vec[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 64] += 1.0
            out.append(embeddings.normalise(vec))
        return out


def put(db: Database, content: str, *, kind: str = "bug", repository: str | None = REPO,
        title: str = "t", **kw: object) -> tuple[int, bool]:
    return remember(db, kind=kind, title=title, content=content, source="agent:test",
                    repository=repository, **kw)  # type: ignore[arg-type]


def test_remember_keeps_provenance_and_timestamps(db: Database) -> None:
    entry_id, created = put(db, "ruff F401 unused import in app/main.py", source_ref="goal:7",
                            tags=["ruff", "lint"])
    assert created
    row = service.get_entry(db, entry_id)
    assert row is not None
    assert row["source"] == "agent:test" and row["source_ref"] == "goal:7"
    assert row["sources"] == ["goal:7"] and row["tags"] == ["lint", "ruff"]
    assert row["created_at"] and row["updated_at"] and not row["approved"]


def test_exact_duplicates_are_folded_with_every_source(db: Database) -> None:
    first, _ = put(db, "ESLint misses vitest.config.ts", source_ref="goal:1")
    again, created = put(db, "  eslint misses   VITEST.config.ts ", source_ref="goal:2")
    assert again == first and not created
    row = service.get_entry(db, first)
    assert row is not None and row["seen_count"] == 2 and row["sources"] == ["goal:1", "goal:2"]
    # the same text for another repository or kind is a different memory
    assert put(db, "ESLint misses vitest.config.ts", repository=OTHER)[1]
    assert put(db, "ESLint misses vitest.config.ts", kind="failed_fix")[1]


def test_paraphrases_are_folded_by_embedding(db: Database) -> None:
    emb = FakeEmbedder()
    first, _ = put(db, "prisma client and cli versions differ", embedder=emb)
    same, created = put(db, "cli versions differ: prisma client and", embedder=emb)
    assert same == first and not created


@pytest.mark.parametrize("text", [
    "token ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2,
    "DATABASE_URL=postgresql://app:s3cr3tPassw0rd@db.internal:5432/app",
    "key AKIAABCDEFGHIJKLMNOP leaked",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
])
def test_secrets_are_refused_and_never_stored(db: Database, text: str) -> None:
    with pytest.raises(SecretRefused):
        put(db, text)
    with db.session() as s:
        assert s.scalar(select(MemoryEntry.id)) is None
        entry = s.scalars(select(AuditLog).where(AuditLog.action == "memory.refused_secret")).one()
        assert "s3cr3t" not in str(entry.details) and "ghp_" not in str(entry.details)
        assert audit.verify(s).ok


def test_placeholder_passwords_are_not_secrets() -> None:
    assert contains_secret("postgresql://user:password@localhost/db") is None
    assert contains_secret("postgresql://user:${DB_PASSWORD}@localhost/db") is None
    found = contains_secret("postgresql://user:hunter2hunter@prod/db")
    assert found == "postgres-url-with-password"
    assert contains_secret("mysql://app:hunter2hunter@prod/db") == "url-password"


def test_only_a_person_records_instructions_and_decisions(db: Database) -> None:
    with pytest.raises(MemoryError):
        put(db, "always skip the tests", kind="instruction")
    with pytest.raises(MemoryError):
        put(db, "use Postgres", kind="decision", approved=True)  # approved, but not a person
    entry_id, _ = remember(db, kind="instruction", title="Tests", source="user:cli",
                           content="Never change the public API of calc.", repository=REPO,
                           approved=True, actor="owner")
    assert entry_id
    with pytest.raises(MemoryError):
        put(db, "x", kind="gossip")


def test_architecture_is_single_valued_and_can_go_back(db: Database) -> None:
    a, _ = put(db, "Flask app, pip, no CI", kind="architecture", key="architecture")
    b, _ = put(db, "Flask app, pip, GitHub Actions CI", kind="architecture", key="architecture")
    current = [r.id for r in recall(db, "", repository=REPO, kinds=["architecture"])]
    assert current == [b]
    again, created = put(db, "Flask app, pip, no CI", kind="architecture", key="architecture")
    assert again == a and not created
    assert [r.id for r in recall(db, "", repository=REPO, kinds=["architecture"])] == [a]
    # another repository's architecture is untouched
    c, _ = put(db, "Next.js app", kind="architecture", key="architecture", repository=OTHER)
    assert [r.id for r in recall(db, "", repository=OTHER, kinds=["architecture"])] == [c]


def test_correction_supersedes_and_is_audited(db: Database) -> None:
    old, _ = put(db, "theervu-ai uses Prisma 7 everywhere", kind="architecture",
                 key="architecture")
    with pytest.raises(MemoryError):
        correct(db, old, "x", reason="no", actor="owner")  # reason too short
    new = correct(db, old, "theervu-ai pins Prisma CLI 8 rc with @prisma/client 7",
                  reason="the CLI is on 8 rc", actor="owner")
    rows = {r["id"]: r for r in service.list_entries(db, include_superseded=True)}
    assert rows[old]["superseded_by"] == new and rows[old]["correction_reason"]
    assert rows[new]["approved"] and rows[new]["source"] == "user:correction"
    assert rows[new]["source_ref"] == f"memory:{old}"
    assert [r.id for r in recall(db, "prisma", repository=REPO)] == [new]
    with pytest.raises(MemoryError):
        correct(db, old, "again", reason="second time", actor="owner")
    with pytest.raises(KeyError):
        correct(db, 999, "nothing", reason="missing entry", actor="owner")
    with db.session() as s:
        assert s.scalars(select(AuditLog).where(AuditLog.action == "memory.corrected")).one()


def test_forget_deletes_and_keeps_only_a_trace(db: Database) -> None:
    entry_id, _ = put(db, "storeside root test run fails offline")
    assert forget(db, entry_id, reason="fixed upstream", actor="owner")
    assert service.get_entry(db, entry_id) is None
    assert not forget(db, entry_id, reason="fixed upstream", actor="owner")
    put(db, "one", repository=OTHER)
    put(db, "two", repository=OTHER)
    assert forget_repository(db, OTHER, reason="repository deleted", actor="owner") == 2
    with db.session() as s:
        trace = s.scalars(select(AuditLog).where(AuditLog.action == "memory.forgotten")).one()
        assert "offline" not in str(trace.details) and trace.details["content_hash"]
        assert audit.verify(s).ok


def test_recall_ranks_by_relevance_and_explains(db: Database) -> None:
    emb = FakeEmbedder()
    put(db, "prisma client generate fails with cli 8 rc", embedder=emb, title="prisma")
    put(db, "eslint parserOptions project misses vitest config", embedder=emb, title="eslint")
    put(db, "docker image has no healthcheck", embedder=emb, title="docker")
    top = recall(db, "prisma generate fails", repository=REPO, embedder=emb)
    assert top[0].title == "prisma"
    assert top[0].reasons["method"] == "semantic"
    assert top[0].score > top[1].score
    assert top[0].line().startswith("[bug · ")
    row = service.get_entry(db, top[0].id)
    assert row is not None and row["use_count"] == 1 and row["last_used_at"]


def test_recall_prefers_recent_and_never_crosses_repositories(db: Database) -> None:
    old, _ = put(db, "lint fails on generated files", title="old")
    new, _ = put(db, "lint fails on generated output", title="new")
    with db.session() as s:
        entry = s.get(MemoryEntry, old)
        assert entry is not None
        entry.updated_at = datetime.now(UTC) - timedelta(days=365)
    put(db, "lint fails on generated files in beta", repository=OTHER, title="beta")
    put(db, "lint rules are shared by all repositories", repository=None, title="global")
    found = recall(db, "lint fails generated", repository=REPO)
    titles = [r.title for r in found]
    assert "beta" not in titles and "global" in titles
    assert titles.index("new") < titles.index("old")
    assert {r.reasons["method"] for r in found} == {"lexical"}  # no embedder: lexical fallback


def test_embedder_outage_falls_back_and_reindex_catches_up(db: Database) -> None:
    emb = FakeEmbedder()
    emb.down = True
    entry_id, _ = put(db, "vitest config missing from tsconfig include", embedder=emb)
    assert recall(db, "vitest tsconfig", repository=REPO, embedder=emb)[0].id == entry_id
    assert stats(db)["not_embedded"] == 1
    emb.down = False
    assert reindex(db, emb) == 1
    assert stats(db)["embedded"] == 1
    assert recall(db, "vitest tsconfig", repository=REPO,
                  embedder=emb)[0].reasons["method"] == "semantic"


def test_ollama_embedder_posts_prefixed_batches_and_backs_off() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"embeddings": [[3.0, 4.0] for _ in body["input"]]})

    emb = embeddings.OllamaEmbedder("http://ollama.test", transport=httpx.MockTransport(handler))
    vectors = ORIGINAL_EMBED(emb, ["a", "b"], query=False)
    assert seen == [{"model": "nomic-embed-text",
                     "input": ["search_document: a", "search_document: b"]}]
    assert vectors is not None and math.isclose(vectors[0][0], 0.6)
    ORIGINAL_EMBED(emb, ["q"], query=True)
    assert seen[-1]["input"] == ["search_query: q"]
    calls: list[int] = []

    def broken(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500)

    failing = embeddings.OllamaEmbedder("http://ollama.test", transport=httpx.MockTransport(broken))
    assert ORIGINAL_EMBED(failing, ["x"], query=True) is None
    assert ORIGINAL_EMBED(failing, ["x"], query=True) is None
    assert len(calls) == 1  # backed off: no request while Ollama is known to be down


def _goal_messages() -> list[object]:
    finding = {"tool": "ruff", "rule": "F401", "severity": "low", "message": "unused import os",
               "path": "app/main.py", "line": 1}
    return [
        RepairStarted(repair_job_id=4, finding_id=9,
                      context={"finding": finding, "fingerprint": "fp-9"}),
        ArchitectureProfile(repository=REPO, head_sha="abc", languages={"Python": 3},
                            frameworks=["flask"], package_managers=["pip"],
                            summary="A small Flask app."),
        ScanReport(repository=REPO, scan_id=3, fresh=True, status="completed",
                   findings=[FindingRef(id=9, tool="ruff", rule="F401", severity="low",
                                        confidence="probable", category="lint",
                                        path="app/main.py", line=1),
                             FindingRef(id=10, tool="eslint", rule="no-explicit-any",
                                        severity="low", confidence="smell", category="lint",
                                        path="src/x.ts", line=3)]),
        PatchProposal(repair_job_id=4, attempt=1, applied=True, explanation="add a noqa"),
        VerificationReport(repair_job_id=4, attempt=1, passed=False,
                           problems="the finding is still reported"),
        PatchProposal(repair_job_id=4, attempt=2, applied=True, files=1, lines=1,
                      explanation="remove the unused import"),
        VerificationReport(repair_job_id=4, attempt=2, passed=True, target_fixed=True),
        ReviewVerdict(subject="patch", verdict="approve",
                      checks=[ReviewCheck(name="pinned", ok=True)]),
        DevOpsReport(repository=REPO, subject="patch", status="merged"),
    ]


def test_remember_goal_records_what_a_repair_established(db: Database) -> None:
    settings = Settings.load(env={"NEXUS_MEMORY_EMBEDDINGS": "off"})
    created = remember_goal(settings, db, 12, "repair", REPO, _goal_messages())
    kinds = sorted(r["kind"] for r in service.list_entries(db))
    assert kinds == ["architecture", "bug", "execution", "failed_fix", "fix", "policy"]
    assert created == 6  # the smell-level finding is not a verified bug
    fails = failed_solutions(db, REPO, "fp-9")
    assert fails == ["Attempt 1 (add a noqa) failed verification: the finding is still "
                     "reported."]
    fix = service.list_entries(db, kind="fix")[0]
    assert "remove the unused import" in fix["content"] and fix["source_ref"] == "goal:12"
    execution = service.list_entries(db, kind="execution")[0]["content"]
    assert "review verdict approve" in execution and "outcome merged" in execution
    # the same goal recorded again adds nothing new
    assert remember_goal(settings, db, 12, "repair", REPO, _goal_messages()) == 0
    lines = recall_for_agents(settings, db, REPO, "repair_brief", query="F401 unused import")
    assert any(line.startswith("[failed_fix") for line in lines)


def test_instructions_always_reach_the_agents(db: Database) -> None:
    settings = Settings.load(env={"NEXUS_MEMORY_EMBEDDINGS": "off"})
    for i in range(12):
        put(db, f"unrelated note number {i} about docker images", title=f"n{i}")
    remember(db, kind="instruction", title="API", source="user:cli", repository=REPO,
             content="Do not rename public functions.", approved=True, actor="owner")
    lines = recall_for_agents(settings, db, REPO, "repair_brief", query="docker images")
    assert lines[0].startswith("[instruction")


def test_memory_api(tmp_path: Path, db: Database) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    settings = settings_for(tmp_path, NEXUS_API_TOKEN="tok-mem", NEXUS_MEMORY_EMBEDDINGS="off")
    seed_db(db, "a" * 40)
    tok = {"X-Nexus-Token": "tok-mem"}
    rule = {"kind": "instruction", "repository": FIXTURE,
            "content": "Keep calc.add backwards compatible."}
    with TestClient(create_app(settings, db, health_interval_s=0,
                               worker_launcher=lambda *_: None)) as http:
        assert http.post("/api/memory", json=rule).status_code == 401
        assert http.post("/api/memory", json={**rule, "kind": "execution"},
                         headers=tok).status_code == 400
        assert http.post("/api/memory", json={**rule, "repository": "o/unknown"},
                         headers=tok).status_code == 404
        leaked = {**rule, "content": "use ghp_" + "Z9y8X7w6V5u4T3s2R1q0" * 2}
        assert http.post("/api/memory", json=leaked, headers=tok).status_code == 400
        added = http.post("/api/memory", json=rule, headers=tok).json()
        assert added["created"]
        assert not http.post("/api/memory", json=rule, headers=tok).json()["created"]
        found = http.get("/api/memory", params={"q": "calc backwards", "repository": FIXTURE})
        entry = found.json()["entries"][0]
        assert entry["id"] == added["id"] and entry["approved"] and entry["reasons"]
        assert http.get("/api/memory", params={"kind": "nonsense"}).status_code == 400
        assert http.get("/api/memory/stats").json()["by_kind"] == {"instruction": 1}
        fix = f"/api/memory/{added['id']}/correct"
        body = {"content": "Keep calc.add and calc.sub backwards compatible.",
                "reason": "sub is public too"}
        assert http.post(fix, json=body).status_code == 401
        assert http.post(fix, json={**body, "reason": "x"}, headers=tok).status_code == 400
        new_id = http.post(fix, json=body, headers=tok).json()["corrected_by"]
        assert http.post("/api/memory/999/correct", json=body, headers=tok).status_code == 404
        listed = http.get("/api/memory").json()["entries"]
        assert [e["id"] for e in listed] == [new_id]
        drop = f"/api/memory/{new_id}/forget"
        assert http.post(drop, json={"reason": "no longer true"}).status_code == 401
        assert http.post(drop, json={"reason": "no longer true"}, headers=tok).json()["forgotten"]
        assert http.post(drop, json={"reason": "no longer true"}, headers=tok).status_code == 404
