from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from nexus import audit
from nexus.ai.models import AIRequest, AIResponse
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.models import (
    AuditLog,
    Notification,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient
from nexus.github.writer import GitHubWriter
from nexus.intelligence.findings import Finding
from nexus.intelligence.scan_service import Analysis
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, EditError, apply_edits
from nexus.repair.merge_gate import GateInput, evaluate
from nexus.workspace.clones import CloneResult
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote

pytestmark = pytest.mark.anyio
FIXTURE = f"{OWNER}/nexus-sandbox-fixture"
BUGGY = "def average(values):\n    return sum(values) / len(values) + 1\n"
FIXED = "def average(values):\n    return sum(values) / len(values)\n"


def settings_for(tmp_path: Path, **env: str) -> Settings:
    base = {"NEXUS_GITHUB_OWNER": OWNER, "NEXUS_DATA_DIR": str(tmp_path / "data"),
            "NEXUS_WRITE_ALLOWLIST": "", "NEXUS_MAX_PRS_PER_DAY": "3"}
    return Settings.load(env={**base, **env}, root=tmp_path)


def fixture_settings_for(tmp_path: Path, **env: str) -> Settings:
    """Explicitly opt-in sandbox fixture settings for workflow tests."""
    merged = {
        "NEXUS_FIXTURE_MODE_ENABLED": "true",
        "NEXUS_BRANCH_PUSH_ENABLED": "true",
        "NEXUS_AUTO_OPEN_PR": "true",
        "NEXUS_AUTO_MERGE": "true",
        **env,
    }
    return settings_for(tmp_path, **merged)


def credential(purpose: str = "write") -> GitHubCredential:
    return GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose=purpose)


def writer_for(remote: FakeRemote, settings: Settings, db: Database) -> GitHubWriter:
    return GitHubWriter(credential("write"), WritePolicy(settings, db), db,
                        transport=remote.transport())


def reader_for(remote: FakeRemote) -> GitHubClient:
    return GitHubClient(credential("read"), transport=remote.transport())


# ------------------------------------------------------------------ edits
def test_apply_edits_and_guards(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(BUGGY + "x = 1\nx = 1\n", encoding="utf-8")
    patch = apply_edits(tmp_path, [Edit("m.py", "/ len(values) + 1", "/ len(values)")])
    assert patch.changes[0].added == 1 and patch.changes[0].removed == 1
    assert "+    return sum(values) / len(values)" in patch.diff and len(patch.diff_hash) == 64
    with pytest.raises(EditError, match="exactly once"):
        apply_edits(tmp_path, [Edit("m.py", "x = 1", "x = 2")])
    for bad in ("../evil.py", "/etc/passwd", ".git/config", "a/../../b"):
        with pytest.raises(EditError):
            apply_edits(tmp_path, [Edit(bad, "a", "b")])
    with pytest.raises(EditError, match="does not exist"):
        apply_edits(tmp_path, [Edit("nope.py", "a", "b")])
    created = apply_edits(tmp_path, [Edit("tests/test_new.py", "", "def test_x():\n    pass\n")])
    assert created.changes[0].created


def test_edit_parse_rejects_bad_shapes() -> None:
    with pytest.raises(EditError):
        Edit.parse_many([])
    with pytest.raises(EditError):
        Edit.parse_many([{"path": "a", "search": "x", "replace": "x"}])
    with pytest.raises(EditError):
        Edit.parse_many([{"path": "a", "search": 1, "replace": "x"}])
    assert Edit.parse_many([{"path": "./a.py", "search": "x", "replace": "y"}])[0].path == "a.py"


# ------------------------------------------------------------------ writer
async def test_writer_refuses_existing_repos_before_any_request(tmp_path: Path,
                                                               db: Database) -> None:
    remote = FakeRemote()
    sha = remote.add_repo(f"{OWNER}/production-app", {"a.py": "x"})
    async with writer_for(remote, settings_for(tmp_path), db) as w:
        with pytest.raises(PolicyViolation, match="allowlist"):
            await w.create_branch(f"{OWNER}/production-app", "nexus/fix/x", sha, "main")
        with pytest.raises(PolicyViolation):
            await w.commit_files(f"{OWNER}/production-app", "nexus/fix/x", "main", sha,
                                 {"a.py": "y"}, "m")
        with pytest.raises(PolicyViolation):
            await w.open_pull_request(f"{OWNER}/production-app", "nexus/fix/x", "main", "t", "b")
    assert remote.requests == []


async def test_writer_commit_flow_and_guards(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    base = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    async with writer_for(remote, fixture_settings_for(tmp_path), db) as w:
        with pytest.raises(PolicyViolation):
            await w.create_branch(FIXTURE, "main", base, "main")
        await w.create_branch(FIXTURE, "nexus/fix/avg", base, "main")
        result = await w.commit_files(FIXTURE, "nexus/fix/avg", "main", base,
                                      {"calc.py": FIXED}, "fix")
        assert remote.files_at(FIXTURE, "nexus/fix/avg")["calc.py"] == FIXED
        assert remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
        with pytest.raises(PolicyViolation, match="moved"):  # stale expected head
            await w.commit_files(FIXTURE, "nexus/fix/avg", "main", base, {"calc.py": "x"}, "m")
        with pytest.raises(PolicyViolation):
            await w.commit_files(FIXTURE, "nexus/fix/avg", "main", result.sha,
                                 {"../x": "y"}, "m")
        with pytest.raises(PolicyViolation):
            await w.delete_branch(FIXTURE, "main", "main")
    with db.session() as s:
        details = json.dumps([r.details for r in s.scalars(select(AuditLog))])
    assert FAKE_TOKEN not in details
    assert all(b is None or b.get("force", False) is False for _m, _p, b in remote.writes())


async def test_stop_file_blocks_writer(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    base = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    settings = settings_for(tmp_path)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("x", encoding="utf-8")
    async with writer_for(remote, settings, db) as w:
        with pytest.raises(PolicyViolation, match="emergency stop"):
            await w.create_branch(FIXTURE, "nexus/fix/avg", base, "main")
    assert remote.requests == []


async def test_create_private_repo_and_seed(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    async with writer_for(remote, fixture_settings_for(tmp_path), db) as w:
        await w.create_private_repository("nexus-sandbox-fixture", "fixture")
        head = await w.ref_sha(FIXTURE, "main")
        assert head
        await w.commit_files(FIXTURE, "main", "main", head, {"calc.py": BUGGY}, "seed")
    assert remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
    body = next(b for m, p, b in remote.requests if p == "/user/repos")
    assert body["private"] is True


# ------------------------------------------------------------------ merge gate
async def _open_pr(remote: FakeRemote, w: GitHubWriter) -> tuple[str, int]:
    base = remote.repos[FIXTURE].refs["main"]
    await w.create_branch(FIXTURE, "nexus/fix/avg", base, "main")
    c = await w.commit_files(FIXTURE, "nexus/fix/avg", "main", base, {"calc.py": FIXED}, "fix")
    pr = await w.open_pull_request(FIXTURE, "nexus/fix/avg", "main", "t", "b")
    return c.sha, int(pr["number"])


def gate_input(head: str, number: int, **kw: Any) -> GateInput:
    values: dict[str, Any] = {
        "full_name": FIXTURE, "default_branch": "main", "pr_number": number,
        "branch": "nexus/fix/avg", "head_sha": head, "risk_tier": "low", "verified": True,
        "files": {"calc.py": (1, 1)}, "author": OWNER}
    values.update(kw)
    return GateInput(**values)


async def test_merge_gate_conditions(tmp_path: Path, db: Database) -> None:
    remote = FakeRemote()
    remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    settings = fixture_settings_for(tmp_path)
    policy = WritePolicy(settings, db)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        head, number = await _open_pr(remote, w)
        ok = await evaluate(r, policy, gate_input(head, number))
        assert ok.allowed, ok.reasons
        assert any("no CI configured" in x for x in ok.reasons)
        for kw, why in (({"risk_tier": "medium"}, "risk"), ({"verified": False}, "verification"),
                        ({"head_sha": "0" * 40}, "pinned"), ({"files": {"x.py": (1, 0)}}, "file"),
                        ({"author": "someone"}, "not opened")):
            d = await evaluate(r, policy, gate_input(head, number, **kw))
            assert not d.allowed and why in " ".join(d.reasons)
        remote.repos[FIXTURE].workflows = 1
        pending = await evaluate(r, policy, gate_input(head, number))
        assert not pending.allowed and pending.pending
        remote.repos[FIXTURE].check_runs = [{"name": "ci", "status": "completed",
                                             "conclusion": "failure"}]
        failed = await evaluate(r, policy, gate_input(head, number))
        assert not failed.allowed and not failed.pending and "failed" in failed.reasons[0]
        remote.repos[FIXTURE].check_runs = [{"name": "ci", "status": "completed",
                                             "conclusion": "success"}]
        assert (await evaluate(r, policy, gate_input(head, number))).allowed
        remote.repos[FIXTURE].mergeable = False
        assert not (await evaluate(r, policy, gate_input(head, number))).allowed
    no_merge = WritePolicy(fixture_settings_for(tmp_path, NEXUS_AUTO_MERGE="false"), db)
    async with reader_for(remote) as r:
        d = await evaluate(r, no_merge, gate_input(head, number))
        assert not d.allowed and "approval" in d.reasons[0]


# ------------------------------------------------------------------ full repair flow
def alerts(db: Database) -> dict[str, tuple[str, str]]:
    """Notifications raised for repairs: category -> (severity, title)."""
    with db.session() as s:
        return {n.category: (n.severity, n.title) for n in s.scalars(select(Notification))
                if n.source == "repair"}


class FakeRouter:
    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self.answers = answers
        self.requests: list[AIRequest] = []

    async def generate(self, request: AIRequest, repo: str | None = None) -> AIResponse:
        self.requests.append(request)
        answer = self.answers[min(len(self.requests) - 1, len(self.answers) - 1)]
        return AIResponse(json.dumps(answer), "ollama", "fake-model", "local", 5)


GOOD = {"explanation": "remove the stray + 1",
        "edits": [{"path": "calc.py", "search": "/ len(values) + 1", "replace": "/ len(values)"}]}
BAD = {"explanation": "wrong", "edits": [{"path": "calc.py", "search": "nope", "replace": "x"}]}


def seed_db(db: Database, head: str, full_name: str = FIXTURE) -> int:
    with db.session() as s:
        repo = Repository(id=1, full_name=full_name, is_fork=False, is_archived=False,
                          name=full_name.split("/")[1],
                          owner=OWNER, html_url="https://x", visibility="private",
                          is_private=True, can_push=True, default_branch="main")
        s.add(repo)
        s.flush()
        scan = RepositoryScan(repository_id=repo.id, status="succeeded", head_sha=head,
                              summary={"coverage": 1.0})
        s.add(scan)
        s.flush()
        f = Finding("pytest", "test-failure", "high", "confirmed", "test",
                    "test_average failed", "calc.py", 2)
        row = ScanFinding(scan_id=scan.id, repository_id=repo.id, tool=f.tool, rule=f.rule,
                          severity=f.severity, confidence=f.confidence, category=f.category,
                          message=f.message, path=f.path, line=f.line, fingerprint=f.fingerprint)
        s.add(row)
        s.flush()
        return row.id


def patch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, head: str,
              content: str = BUGGY) -> None:
    clone = tmp_path / "clone"
    clone.mkdir(exist_ok=True)
    (clone / "calc.py").write_text(content, encoding="utf-8")

    def fake_clone(*_a: object, **_k: object) -> CloneResult:
        return CloneResult(FIXTURE, clone, head, "unchanged")

    def fake_analyze(_settings: object, root: Path, deep: bool, sandbox: object) -> Analysis:
        text = (root / "calc.py").read_text(encoding="utf-8")
        findings = []
        if "+ 1" in text:
            findings.append(Finding("pytest", "test-failure", "high", "confirmed", "test",
                                    "test_average failed", "calc.py", 2))
        if "import os" in text:
            findings.append(Finding("ruff", "F401", "medium", "probable", "lint", "unused os",
                                    "calc.py", 1))
        now_iso = datetime.now(UTC).isoformat()
        profile: dict[str, object] = {
            "python": [{
                "path": ".",
                "manager": "pip",
                "requirement_files": [],
                "has_pyproject": False,
                "has_tests": True,
                "has_typecheck": False,
            }]
        }
        steps: list[dict[str, object]] = [
            {
                "name": "ruff:.",
                "tool": "ruff",
                "tool_version": "ruff@test",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": now_iso,
                "completed_at": now_iso,
                "duration_s": 0.1,
                "image": "python:3.12-slim-bookworm",
                "analysis": True,
            },
            {
                "name": "bandit:.",
                "tool": "bandit",
                "tool_version": "bandit@test",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": now_iso,
                "completed_at": now_iso,
                "duration_s": 0.1,
                "image": "python:3.12-slim-bookworm",
                "analysis": True,
            },
            {
                "name": "pytest:.",
                "tool": "pytest",
                "tool_version": "pytest@test",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": now_iso,
                "completed_at": now_iso,
                "duration_s": 0.1,
                "image": "python:3.12-slim-bookworm",
                "analysis": True,
            },
        ]
        return Analysis(findings, steps, profile, {
            "tool": "nexus-secrets", "tool_version": "builtin", "exit_code": 0,
            "timed_out": False, "output_valid": True, "started_at": now_iso,
            "completed_at": now_iso, "image": "host-read-only",
        })

    monkeypatch.setattr(repair_service, "ensure_clone", fake_clone)
    monkeypatch.setattr(repair_service, "analyze_tree", fake_analyze)


async def test_repair_end_to_end_merges_low_risk_fix(tmp_path: Path, db: Database,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(tmp_path)
    router = FakeRouter([BAD, GOOD])  # first answer unusable -> retried with feedback
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id, router=router,  # type: ignore[arg-type]
                                                  writer=w, reader=r)
        assert out.status == "pr_opened", out.reasons  # PR open never auto-merges inline
        merged = await repair_service.merge_approved_pr(settings, db, out.job_id,
                                                        writer=w, reader=r)
    assert merged.status == "merged", merged.reasons
    assert remote.files_at(FIXTURE, "main")["calc.py"] == FIXED
    assert any(b.startswith("nexus/fix/") for b in remote.repos[FIXTURE].refs)  # not auto-deleted
    assert "could not be applied" in router.requests[1].prompt
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert job.status == "merged" and job.risk_tier == "low" and job.attempts == 2
        assert s.get(ScanFinding, finding_id).status == "fixed"  # type: ignore[union-attr]
        assert audit.verify(s).ok
    assert not (settings.workspace_dir / "jobs" / f"job-{job.id}").exists()
    raised = alerts(db)  # the owner hears about the PR and the merge, nothing else
    assert set(raised) == {"pr_opened", "pr_merged"}
    assert raised["pr_opened"] == ("SUCCESS", f"Pull request opened: {FIXTURE} #1")
    assert raised["pr_merged"][1] == f"Merged: {FIXTURE} #1"


async def test_repair_rejects_fix_that_introduces_problems(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    sneaky = {"explanation": "x", "edits": [{"path": "calc.py", "search": "def average",
                                             "replace": "import os\ndef average"}]}
    settings = fixture_settings_for(tmp_path)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([sneaky]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
    assert out.status == "failed"
    assert remote.writes() == []
    with db.session() as s:
        assert s.get(ScanFinding, finding_id).status == "open"  # type: ignore[union-attr]
    assert alerts(db) == {"repair_failed": ("WARNING", f"Repair failed: {FIXTURE}")}


async def test_repair_on_existing_repo_is_only_a_proposal(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    full = f"{OWNER}/production-app"
    head = remote.add_repo(full, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head, full)
    settings = fixture_settings_for(tmp_path)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
    assert out.status == "proposed" and ("allowlist" in out.reasons[0]
                                         or "disabled" in out.reasons[0]
                                         or "deny" in out.reasons[0])
    assert remote.writes() == []


async def test_repair_blocks_high_risk_paths(tmp_path: Path, db: Database,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    (tmp_path / "clone" / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / "clone" / ".github" / "workflows" / "ci.yml").write_text("on: push\n",
                                                                         encoding="utf-8")
    finding_id = seed_db(db, head)
    evil = {"explanation": "x", "edits": [{"path": ".github/workflows/ci.yml",
                                           "search": "on: push", "replace": "on: pull_request"}]}
    settings = fixture_settings_for(tmp_path)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([evil]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
    assert out.status == "blocked" and out.risk_tier == "critical"
    assert remote.writes() == []


async def test_repair_rolls_back_branch_on_failure(tmp_path: Path, db: Database,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    finding_id = seed_db(db, head)
    settings = fixture_settings_for(tmp_path)

    async def boom(*_a: object, **_k: object) -> dict[str, Any]:
        raise PolicyViolation("daily PR cap reached")

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        monkeypatch.setattr(w, "open_pull_request", boom)
        out = await repair_service.repair_finding(settings, db, finding_id,
                                                  router=FakeRouter([GOOD]),  # type: ignore[arg-type]
                                                  writer=w, reader=r)
    assert out.status == "failed"  # remote feature branch is preserved safely, never auto-deleted
    assert any(b.startswith("nexus/fix/") for b in remote.repos[FIXTURE].refs)
    assert set(alerts(db)) == {"repair_failed"}  # no "PR opened" for a PR that never was
    assert remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
