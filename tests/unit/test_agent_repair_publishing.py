"""Regression and FakeRemote E2E tests for agent repair, review feedback, and publishing."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from nexus import audit
from nexus.agents import workflows
from nexus.agents.messages import ReviewVerdict, decode
from nexus.ai.keys import KeySlot
from nexus.ai.models import AIRequest, AIResponse
from nexus.ai.router import AIRouter
from nexus.config import Settings
from nexus.core.policy import PolicyViolation
from nexus.core.policy.autonomy import AutonomyPolicy
from nexus.db.models import (
    AgentMessage,
    Approval,
    AuditLog,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.execution.sandbox import StepResult
from nexus.intelligence.findings import Finding
from nexus.intelligence.scan_service import Analysis
from nexus.intelligence.scanners import parse_node_test
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, EditError, apply_edits
from nexus.repair.generator import FindingContext, build_prompt
from nexus.repair.improvements import ImprovementCandidate, build_improvement_patch_prompt
from nexus.workspace.clones import CloneResult
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_agents import FakeServices, goal_row
from tests.unit.test_repair import (
    BUGGY,
    FIXED,
    FakeRouter,
    reader_for,
    writer_for,
)

pytestmark = pytest.mark.anyio
REAL_REPO = f"{OWNER}/storeside"
APPROVE = {"verdict": "approve", "concerns": []}
GOOD = {
    "explanation": "remove stray + 1 from average",
    "edits": [{"path": "calc.py", "search": "/ len(values) + 1", "replace": "/ len(values)"}],
}


def _real_settings(tmp_path: Path, **env: str) -> Settings:
    base = {
        "NEXUS_GITHUB_OWNER": OWNER,
        "NEXUS_DATA_DIR": str(tmp_path / "data"),
        "NEXUS_BRANCH_PUSH_ENABLED": "true",
        "NEXUS_BRANCH_PUSH_SCOPE": "allowlist",
        "NEXUS_BRANCH_PUSH_ALLOWLIST": REAL_REPO,
        "NEXUS_BRANCH_PUSH_REQUIRE_PROTECTED_DEFAULT": "true",
        "NEXUS_WRITE_ALLOWLIST": "",
        "NEXUS_SCAN_ALLOWLIST": "storeside",
        "NEXUS_AUTO_OPEN_PR": "false",
        "NEXUS_AUTO_MERGE": "false",
        "NEXUS_FIXTURE_MODE_ENABLED": "false",
    }
    return Settings.load(env={**base, **env}, root=tmp_path)


def _seed_real_repo(db: Database, head: str, full_name: str = REAL_REPO) -> int:
    with db.session() as s:
        repo = Repository(
            id=1,
            full_name=full_name,
            name=full_name.split("/")[1],
            owner=OWNER,
            html_url=f"https://github.com/{full_name}",
            visibility="public",
            is_private=False,
            is_fork=False,
            is_archived=False,
            is_disabled=False,
            access_status="accessible",
            can_push=True,
            default_branch="main",
            default_branch_protected=True,
        )
        s.add(repo)
        s.flush()
        scan = RepositoryScan(
            repository_id=repo.id,
            status="succeeded",
            head_sha=head,
            summary={"coverage": 1.0},
        )
        s.add(scan)
        s.flush()
        finding = Finding(
            "pytest", "test-failure", "high", "confirmed", "test",
            "test_average failed", "calc.py", 2,
        )
        row = ScanFinding(
            scan_id=scan.id,
            repository_id=repo.id,
            tool=finding.tool,
            rule=finding.rule,
            severity=finding.severity,
            confidence=finding.confidence,
            category=finding.category,
            message=finding.message,
            path=finding.path,
            line=finding.line,
            fingerprint=finding.fingerprint,
        )
        s.add(row)
        s.flush()
        return row.id


def _steps(now_iso: str, *, pytest_exit: int = 0) -> list[dict[str, Any]]:
    def _mk(name: str, tool: str, exit_code: int) -> dict[str, Any]:
        return {
            "name": name,
            "tool": tool,
            "tool_version": f"{tool}@test",
            "exit_code": exit_code,
            "timed_out": False,
            "output_valid": True,
            "started_at": now_iso,
            "completed_at": now_iso,
            "duration_s": 0.1,
            "image": "python:3.12-slim-bookworm",
            "analysis": True,
        }

    return [
        _mk("ruff:.", "ruff", 0),
        _mk("bandit:.", "bandit", 0),
        _mk("pytest:.", "pytest", pytest_exit),
    ]


def _patch_real_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    head: str,
    *,
    full_name: str = REAL_REPO,
    content: str = BUGGY,
    extra_findings_fn: Any = None,
    pytest_exit_fn: Any = None,
) -> Path:
    clone = tmp_path / "clone"
    clone.mkdir(exist_ok=True)
    (clone / "calc.py").write_text(content, encoding="utf-8")

    def fake_clone(*_a: object, **_k: object) -> CloneResult:
        return CloneResult(full_name, clone, head, "unchanged")

    def fake_analyze(_settings: object, root: Path, deep: bool, sandbox: object) -> Analysis:
        text = (root / "calc.py").read_text(encoding="utf-8")
        findings: list[Finding] = []
        if "+ 1" in text:
            findings.append(Finding(
                "pytest", "test-failure", "high", "confirmed", "test",
                "test_average failed", "calc.py", 2,
            ))
        if extra_findings_fn is not None:
            findings.extend(extra_findings_fn(text))
        now_iso = datetime.now(UTC).isoformat()
        profile: dict[str, Any] = {
            "python": [{
                "path": ".",
                "manager": "pip",
                "requirement_files": [],
                "has_pyproject": False,
                "has_tests": True,
                "has_typecheck": False,
            }]
        }
        p_exit = int(pytest_exit_fn(text)) if pytest_exit_fn is not None else 0
        return Analysis(findings, _steps(now_iso, pytest_exit=p_exit), profile, {
            "tool": "nexus-secrets",
            "tool_version": "builtin",
            "exit_code": 0,
            "timed_out": False,
            "output_valid": True,
            "started_at": now_iso,
            "completed_at": now_iso,
            "image": "host-read-only",
        })

    monkeypatch.setattr(repair_service, "ensure_clone", fake_clone)
    monkeypatch.setattr(repair_service, "analyze_tree", fake_analyze)
    return clone


# ------------------------------------------------------------------ edits & prompts
def test_zero_and_multiple_match_edits_give_actionable_errors(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("alpha = 1\nbeta = 2\nalpha = 1\n", encoding="utf-8")

    with pytest.raises(EditError, match=r"matched 0.*nearest line 2: 'beta = 2'"):
        apply_edits(tmp_path, [Edit("sample.py", "beta = 99", "beta = 3")])

    with pytest.raises(EditError, match=r"matched 2 at lines 1, 3"):
        apply_edits(tmp_path, [Edit("sample.py", "alpha = 1", "alpha = 2")])

    # Original file must remain unmodified after failed anchors.
    assert target.read_text(encoding="utf-8") == "alpha = 1\nbeta = 2\nalpha = 1\n"


def test_generator_prompt_loads_tsconfig_and_feedback_file_and_forbids_suppression(
    tmp_path: Path,
) -> None:
    api_dir = tmp_path / "apps" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "vitest.config.ts").write_text("export default {};\n", encoding="utf-8")
    (api_dir / "tsconfig.json").write_text('{"include": ["src/**/*"]}\n', encoding="utf-8")
    (api_dir / "eslint.config.mjs").write_text("export default [];\n", encoding="utf-8")

    finding = FindingContext(
        "eslint",
        "outside-tsconfig",
        "low",
        'Parsing error: "parserOptions.project" file not found: vitest.config.ts',
        "apps/api/vitest.config.ts",
        None,
    )
    feedback = (
        "the edits could not be applied: search text must match exactly once in "
        "apps/api/tsconfig.json (matched 0)"
    )
    prompt = build_prompt(tmp_path, finding, [], feedback)
    assert '<file path="apps/api/vitest.config.ts"' in prompt
    assert '<file path="apps/api/tsconfig.json"' in prompt
    assert '<file path="apps/api/eslint.config.mjs"' in prompt
    assert "matched 0 times" in prompt
    assert "without suppressing warnings" in prompt


def test_improvement_prompt_includes_readonly_tooling_context(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        '{"scripts": {"test": "node --test"}}\n', encoding="utf-8"
    )
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {}}\n', encoding="utf-8")
    cand = ImprovementCandidate(
        actionable=True,
        category="tests",
        title="Add unit test for login",
        target_path="app/api/login/__tests__/route.test.ts",
        expected_benefit="Covers login validation without a live DB",
        scope_paths=("app/api/login/__tests__/route.test.ts",),
        rationale="No test suite exists yet.",
        subject_key="k1",
    )
    prompt = build_improvement_patch_prompt(
        tmp_path, cand, "warning suppression added: // @ts-ignore"
    )
    assert '<file path="package.json" exists="true" editable="false" role="context">' in prompt
    assert "node --test" in prompt
    assert "Warning suppressions are forbidden" in prompt


def test_parse_node_test_preserves_failing_test_and_assertion_over_tap_tail() -> None:
    stdout = "\n".join([
        "TAP version 13",
        "ok 1 - allows explicit origin",
        "not ok 2 - buildCorsHeaders rejects wildcard allowlist entries",
        "  ---",
        "  failureType: 'testCodeFailure'",
        "  error: 'Expected values to be strictly unequal: * !== *'",
        "  code: 'ERR_ASSERTION'",
        "  ---",
        "1..40",
        "# tests 40",
        "# suites 0",
        "# pass 39",
        "# fail 1",
        "# cancelled 0",
        "# skipped 0",
        "# duration_ms 42.1",
    ])
    step = StepResult("node-test:apps/guardian-web", 1, stdout, "", False, 0.5, False)
    findings = parse_node_test(step, "apps/guardian-web")
    assert len(findings) == 1
    msg = findings[0].message
    assert "buildCorsHeaders rejects wildcard allowlist entries" in msg
    assert "ERR_ASSERTION" in msg or "strictly unequal" in msg


# ------------------------------------------------------------------ reviewer model independence
async def test_ai_router_prefers_different_model_when_excluded_and_falls_back_on_single_model(
    tmp_path: Path, db: Database
) -> None:
    class StubProvider:
        def __init__(self, name: str, group: str, model_list: list[str]) -> None:
            self.name = name
            self.quota_group = group
            self._models = model_list

        async def models(self, refresh: bool = False) -> list[str]:
            return list(self._models)

        async def generate(self, request: AIRequest, model: str) -> AIResponse:
            return AIResponse('{"verdict":"approve","concerns":[]}', self.name, model,
                              self.quota_group, 5)

    settings = _real_settings(tmp_path)
    router = AIRouter(
        settings,
        db,
        slots=[KeySlot("gemini", 1, "g1", "env", "k")],
        use_keyring=False,
    )
    router.providers["groq"] = [StubProvider("groq", "grq", ["openai/gpt-oss-120b"])]  # type: ignore[list-item]
    router.providers["gemini"] = [StubProvider("gemini", "gem", ["gemini-2.5-flash"])]  # type: ignore[list-item]
    router.providers["ollama"] = [StubProvider("ollama", "loc", ["qwen3:4b"])]  # type: ignore[list-item]

    # Public review excludes the developer model -> picks gemini instead of groq.
    pub_resp = await router.generate(
        AIRequest("review", "diff", complexity="medium", privacy="public",
                  exclude_models=("openai/gpt-oss-120b",)),
        repo=REAL_REPO,
    )
    assert pub_resp.model == "gemini-2.5-flash"

    # Private review is restricted to Ollama -> falls back to the only local model honestly.
    priv_resp = await router.generate(
        AIRequest("review", "diff", complexity="medium", privacy="private",
                  exclude_models=("qwen3:4b",)),
        repo=f"{OWNER}/private-app",
    )
    assert priv_resp.provider == "ollama" and priv_resp.model == "qwen3:4b"


# ------------------------------------------------------------------ workflow retries & feedback
async def test_anchor_failure_then_corrected_attempt_and_full_push_with_approval(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})
    bad_anchor = {
        "explanation": "wrong anchor",
        "edits": [{"path": "calc.py", "search": "return sum(v) / len(v)", "replace": "x"}],
    }
    router = FakeRouter([bad_anchor, GOOD, APPROVE])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, created = workflows.start_goal(settings, db, "repair", REAL_REPO,
                                             requested_by="test")
        assert created
        await workflows.build_runtime(
            settings, db, FakeServices(router, w, r),
            retry_base_s=0, poll_s=0.02, heartbeat_s=0.05,
        ).run()

    row = goal_row(db, goal)
    assert row.status == "succeeded" and row.summary["result"] == "awaiting_approval"
    assert "matched 0" in router.requests[1].prompt
    assert "nearest line" in router.requests[1].prompt

    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        approval = s.scalars(select(Approval)).one()
        pushed_audit = s.scalars(
            select(AuditLog).where(AuditLog.action == "contribution.pushed")
        ).one()
        assert audit.verify(s).ok

    # Default branch is untouched; feature branch exists with exact verified contents.
    assert remote.files_at(REAL_REPO, "main")["calc.py"] == BUGGY
    assert job.branch is not None and job.branch.startswith("nexus/fix/")
    assert job.head_sha is not None and job.head_sha != head
    assert remote.repos[REAL_REPO].refs[job.branch] == job.head_sha
    assert remote.files_at(REAL_REPO, job.branch)["calc.py"] == FIXED
    assert remote.repos[REAL_REPO].pulls == {}  # real repo PR requires human approval
    assert approval.kind == "open_pr" and approval.status == "pending"
    assert approval.pin == job.head_sha and approval.commit_sha == job.head_sha
    assert f"/commit/{job.head_sha}" in str((approval.details or {}).get("commit_url"))
    assert pushed_audit.details["remote_verified"] is True
    assert pushed_audit.details["remote_diff_matched"] is True

    # Duplicate route call must not create a duplicate commit or PR.
    writes_before = len(remote.writes())
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(repair_service.RepairError, match="not a verified proposal"):
            await repair_service.route_proposal(
                settings, db,
                repair_service.context_from_dict(
                    decode("RepairStarted", _msg_payload(db, goal, "RepairStarted")).context  # type: ignore[attr-defined]
                ),
                job.finding_id, job.id,
                repair_service.RepairOutcome(job.id, "proposed"),
                risk=repair_service.RiskAssessment(job.risk_tier or "low", []),
                files=1, lines=2, writer=w, reader=r,
            )
    assert len(remote.writes()) == writes_before


def _msg_payload(db: Database, goal_id: int, type_name: str) -> dict[str, Any]:
    with db.session() as s:
        return dict(s.scalars(
            select(AgentMessage.payload).where(
                AgentMessage.goal_id == goal_id, AgentMessage.type == type_name
            )
        ).first() or {})


async def test_reviewer_rejection_passes_feedback_and_retries_cleanly(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})
    silenced = {
        "explanation": "silence warning",
        "edits": [{"path": "calc.py", "search": "/ len(values) + 1",
                   "replace": "/ len(values)  # noqa"}],
    }
    router = FakeRouter([silenced, GOOD, APPROVE])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, _ = workflows.start_goal(settings, db, "repair", REAL_REPO, requested_by="test")
        await workflows.build_runtime(
            settings, db, FakeServices(router, w, r),
            retry_base_s=0, poll_s=0.02, heartbeat_s=0.05,
        ).run()

    assert goal_row(db, goal).summary["result"] == "awaiting_approval"
    assert len(router.requests) == 3  # attempt 1 dev, attempt 2 dev, review
    retry_prompt = router.requests[1].prompt
    assert "no_suppression" in retry_prompt
    assert "Warning suppressions are forbidden" in retry_prompt
    with db.session() as s:
        verdicts = [
            decode("ReviewVerdict", m.payload)
            for m in s.scalars(
                select(AgentMessage).where(
                    AgentMessage.goal_id == goal, AgentMessage.type == "ReviewVerdict"
                ).order_by(AgentMessage.id)
            )
        ]
        job = s.scalars(select(RepairJob)).one()
    assert len(verdicts) == 2
    assert isinstance(verdicts[0], ReviewVerdict) and verdicts[0].verdict == "request_changes"
    assert isinstance(verdicts[1], ReviewVerdict) and verdicts[1].verdict == "approve"
    assert job.branch is not None
    assert remote.files_at(REAL_REPO, job.branch)["calc.py"] == FIXED
    assert "# noqa" not in remote.files_at(REAL_REPO, job.branch)["calc.py"]


async def test_failed_test_feedback_separates_new_failure_and_recovers(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False

    def extra_findings(text: str) -> list[Finding]:
        if "BROKEN_CHANGE" in text:
            return [Finding(
                "pytest", "test-failure", "high", "confirmed", "test",
                "FAILED tests/test_calc.py::test_average AssertionError: 0 != 2",
                "tests/test_calc.py", 12,
            )]
        return []

    _patch_real_env(
        monkeypatch, tmp_path, head,
        extra_findings_fn=extra_findings,
        pytest_exit_fn=lambda text: 1 if "BROKEN_CHANGE" in text else 0,
    )
    _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})
    breaks_test = {
        "explanation": "bad edit",
        "edits": [{"path": "calc.py", "search": "/ len(values) + 1",
                   "replace": "/ len(values)  # BROKEN_CHANGE"}],
    }
    router = FakeRouter([breaks_test, GOOD, APPROVE])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, _ = workflows.start_goal(settings, db, "repair", REAL_REPO, requested_by="test")
        await workflows.build_runtime(
            settings, db, FakeServices(router, w, r),
            retry_base_s=0, poll_s=0.02, heartbeat_s=0.05,
        ).run()

    assert goal_row(db, goal).summary["result"] == "awaiting_approval"
    assert "AssertionError: 0 != 2" in router.requests[1].prompt
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
    assert job.branch is not None
    assert "BROKEN_CHANGE" not in remote.files_at(REAL_REPO, job.branch)["calc.py"]


async def test_missing_branch_push_permission_keeps_local_proposal_only(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    _seed_real_repo(db, head)
    settings = _real_settings(tmp_path, NEXUS_BRANCH_PUSH_ENABLED="false")
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal, _ = workflows.start_goal(settings, db, "repair", REAL_REPO, requested_by="test")
        await workflows.build_runtime(
            settings, db, FakeServices(FakeRouter([GOOD, APPROVE]), w, r),
            retry_base_s=0, poll_s=0.02, heartbeat_s=0.05,
        ).run()

    assert goal_row(db, goal).summary["result"] == "proposed"
    assert remote.writes() == []
    with db.session() as s:
        assert s.scalars(select(Approval)).all() == []
        assert s.scalars(select(RepairJob.status)).one() == "proposed"


async def test_stop_file_blocks_push_feature_branch_before_any_remote_write(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    fid = _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})

    # Produce a verified local proposal first, then activate STOP before publishing.
    outcome = await repair_service.repair_finding(
        settings, db, fid, router=FakeRouter([GOOD]), writer=None, reader=None  # type: ignore[arg-type]
    )
    assert outcome.status == "proposed"
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("emergency stop", encoding="utf-8")

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="emergency stop"):
            await repair_service.push_feature_branch(
                settings, db, outcome.job_id, writer=w, reader=r
            )
    assert remote.writes() == []


async def test_remote_content_mismatch_fails_closed_into_uncertain(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head = remote.add_repo(REAL_REPO, {"calc.py": BUGGY})
    remote.repos[REAL_REPO].private = False
    _patch_real_env(monkeypatch, tmp_path, head)
    fid = _seed_real_repo(db, head)
    settings = _real_settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(REAL_REPO, "owner", "assist pilot",
                                                fields={"mode": 3})

    outcome = await repair_service.repair_finding(
        settings, db, fid, router=FakeRouter([GOOD]), writer=None, reader=None  # type: ignore[arg-type]
    )
    assert outcome.status == "proposed"

    # Tamper only the post-push remote readback (after POST /git/commits), keeping pre-push
    # check_patch_integrity() honest so we specifically exercise verify_remote_push().
    import httpx

    tampered = base64.b64encode(b"def average(values): return 999\n").decode("ascii")
    orig_handle = remote.handle

    def tamper_after_commit(request: httpx.Request) -> httpx.Response:
        committed = any(m == "POST" and p.endswith("/git/commits") for m, p, _ in remote.requests)
        if committed and request.method == "GET" and request.url.path.endswith("/contents/calc.py"):
            remote.requests.append((request.method, request.url.path, None))
            return httpx.Response(200, json={"encoding": "base64", "content": tampered})
        return orig_handle(request)

    class _TamperedRemote(FakeRemote):
        def transport(self) -> httpx.MockTransport:
            return httpx.MockTransport(tamper_after_commit)

    t_remote = _TamperedRemote()
    t_remote.repos = remote.repos
    t_remote.blobs = remote.blobs
    t_remote.requests = remote.requests
    async with writer_for(t_remote, settings, db) as w, reader_for(t_remote) as r:
        pushed = await repair_service.push_feature_branch(
            settings, db, outcome.job_id, writer=w, reader=r
        )
    assert pushed.status == "uncertain"
    assert "remote content mismatch" in "; ".join(pushed.reasons)
    assert remote.files_at(REAL_REPO, "main")["calc.py"] == BUGGY
