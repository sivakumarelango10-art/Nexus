"""Regression tests for full-lifecycle hardening across push, retries, priority, AI, reports."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from nexus import audit
from nexus.ai.keys import KeySlot
from nexus.ai.models import AIRequest
from nexus.ai.providers.base import _parse_retry_after
from nexus.ai.router import AIRouter
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, WritePolicy
from nexus.db.models import (
    AIUsage,
    Approval,
    AuditLog,
    DiscoveryRun,
    OperationIntent,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient
from nexus.github.writer import GitHubWriter
from nexus.intelligence.coverage import coverage_of
from nexus.intelligence.scan_service import analyze_tree
from nexus.ops.contribution_report import (
    build_contribution_report,
    render_markdown,
    render_notification_summary,
)
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, apply_edits
from nexus.repair.fixture import finding_priority_key
from nexus.repair.improvements import (
    _normalize_rel,
    has_prior_or_duplicate_work,
    make_subject_key,
)
from nexus.repair.verification import build_verification_evidence
from nexus.workspace import clones as clones_mod
from nexus.workspace.clones import CloneError, _run_git_transient_retry
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote

pytestmark = pytest.mark.anyio
APP = f"{OWNER}/lifecycle-app"


def _settings(tmp_path: Path, **extra: str) -> Settings:
    return Settings.load(
        root=tmp_path,
        env={
            "NEXUS_GITHUB_OWNER": OWNER,
            "NEXUS_DATA_DIR": str(tmp_path / "data"),
            "NEXUS_SCAN_ALLOWLIST": "lifecycle-app",
            "NEXUS_BRANCH_PUSH_ENABLED": "true",
            "NEXUS_BRANCH_PUSH_SCOPE": "allowlist",
            "NEXUS_BRANCH_PUSH_ALLOWLIST": APP,
            "NEXUS_WRITE_ALLOWLIST": "",
            "NEXUS_AUTO_OPEN_PR": "false",
            "NEXUS_AUTO_MERGE": "false",
            "NEXUS_DAILY_COMMIT": "false",
            **extra,
        },
    )


def _seed_verified_job(
    tmp_path: Path,
    db: Database,
    base_sha: str,
    orig_files: dict[str, str],
    new_content: str,
) -> int:
    work = tmp_path / "patch_src"
    work.mkdir(parents=True, exist_ok=True)
    for rel, txt in orig_files.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    patch = apply_edits(
        work,
        [Edit("app.py", orig_files["app.py"], new_content)],
    )
    now_iso = datetime.now(UTC).isoformat()
    steps = [
        {
            "name": name,
            "tool": name.split(":", 1)[0],
            "tool_version": f"{name}@test",
            "exit_code": 0,
            "timed_out": False,
            "output_valid": True,
            "started_at": now_iso,
            "completed_at": now_iso,
            "duration_s": 0.1,
            "image": "python:3.12-slim-bookworm",
            "analysis": True,
        }
        for name in ("ruff:.", "bandit:.", "secrets:.")
    ]
    ok, ev, probs = build_verification_evidence(
        profile={"python": [{"path": ".", "has_tests": False}]},
        steps=steps,
        base_sha=base_sha,
        diff_hash=patch.diff_hash,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        changed_paths=["app.py"],
    )
    assert ok, probs
    with db.session() as s:
        s.add(
            Repository(
                id=101,
                full_name=APP,
                name="lifecycle-app",
                owner=OWNER,
                html_url=f"https://github.com/{APP}",
                visibility="private",
                is_private=True,
                is_fork=False,
                is_archived=False,
                can_push=True,
                default_branch="main",
                last_commit_sha=base_sha,
            )
        )
        s.flush()
        job = RepairJob(
            repository_id=101,
            base_sha=base_sha,
            job_kind="improvement",
            status="proposed",
            subject_key="abcd1234ef567890",
            benefit="Validate empty input explicitly before division.",
            explanation="Guard zero denominator in app.py",
            risk_tier="low",
            risk_reasons=["small scoped change"],
            diff=patch.diff,
            diff_hash=patch.diff_hash,
            patch=dict(patch.contents),
            change_stats={"files": 1, "lines": 2},
            verification=ev,
            gate={
                "category": "reliability",
                "title": "Guard zero denominator",
                "target_path": "app.py",
            },
        )
        s.add(job)
        s.flush()
        audit.append(
            s,
            "repair",
            "contribution.verified",
            APP,
            {"job_id": job.id, "base_sha": base_sha, "diff_hash": patch.diff_hash},
        )
        return job.id


async def test_push_feature_branch_verifies_remote_sha_and_diff(
    tmp_path: Path, db: Database
) -> None:
    files = {"app.py": "def ratio(a: float, b: float) -> float:\n    return a / b\n"}
    fixed = "def ratio(a: float, b: float) -> float:\n    return 0.0 if b == 0 else a / b\n"
    remote = FakeRemote()
    base_sha = remote.add_repo(APP, files)
    settings = _settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "allow push", fields={"mode": 3})
    job_id = _seed_verified_job(tmp_path, db, base_sha, files, fixed)

    w_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    r_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with (
        GitHubWriter(w_cred, WritePolicy(settings, db), db, transport=remote.transport()) as w,
        GitHubClient(r_cred, transport=remote.transport()) as r,
    ):
        out = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)

    assert out.status == "branch_pushed"
    assert out.branch and out.head_sha
    assert "remotely verified" in out.reasons[0]
    with db.session() as s:
        intent = s.scalars(select(OperationIntent)).one()
        assert intent.status == "succeeded"
        rv = intent.result["remote_verification"]
        assert rv["remote_verified"] is True and rv["diff_matched"] is True
        assert rv["remote_sha"] == out.head_sha
        ev = s.scalars(
            select(AuditLog).where(AuditLog.action == "contribution.pushed")
        ).one()
        assert ev.details["remote_verified"] is True
        assert ev.details["remote_diff_matched"] is True
        rj = s.get(RepairJob, job_id)
        assert rj is not None
        assert (rj.branch_push_policy_snapshot or {})["remote_verification"]["remote_verified"]


async def test_push_feature_branch_fails_closed_on_remote_content_mismatch(
    tmp_path: Path, db: Database
) -> None:
    files = {"app.py": "def ratio(a: float, b: float) -> float:\n    return a / b\n"}
    fixed = "def ratio(a: float, b: float) -> float:\n    return 0.0 if b == 0 else a / b\n"
    tampered = "def ratio(a: float, b: float) -> float:\n    return -999.0\n"
    remote = FakeRemote()
    base_sha = remote.add_repo(APP, files)
    settings = _settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "allow push", fields={"mode": 3})
    job_id = _seed_verified_job(tmp_path, db, base_sha, files, fixed)

    # Inject tampered remote file on contents fetch after commit (simulating mismatch).
    remote.inject.append((
        "GET",
        r"/contents/app\.py$",
        httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": base64.b64encode(tampered.encode()).decode(),
            },
        ),
    ))
    # First contents read is check_patch_integrity (at base_sha); tamper second read on new commit!
    # Reorder so check_patch_integrity passes and verify_remote_push sees the tampered file.
    remote.inject.clear()
    call_count = {"app_reads": 0}
    orig_handle = remote.handle

    def tamper_verify(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/contents/app.py"):
            call_count["app_reads"] += 1
            if call_count["app_reads"] == 3:
                return httpx.Response(
                    200,
                    json={
                        "encoding": "base64",
                        "content": base64.b64encode(tampered.encode()).decode(),
                    },
                )
        return orig_handle(req)

    transport = httpx.MockTransport(tamper_verify)
    w_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    r_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with (
        GitHubWriter(w_cred, WritePolicy(settings, db), db, transport=remote.transport()) as w,
        GitHubClient(r_cred, transport=transport) as r,
    ):
        out = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)

    assert out.status == "uncertain"
    assert any("mismatch" in x for x in out.reasons)
    with db.session() as s:
        intent = s.scalars(select(OperationIntent)).one()
        assert intent.status == "reconciliation_required"
        rj = s.get(RepairJob, job_id)
        assert rj is not None and rj.status == "uncertain"


def test_transient_git_retry_retries_network_but_not_auth() -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise CloneError("git fetch failed: RPC failed; HTTP 503 curl 22")
        return "ok"

    assert _run_git_transient_retry(flaky, retries=2, sleep=sleeps.append) == "ok"
    assert calls["n"] == 3 and sleeps == [1.5, 3.0]

    auth_calls = {"n": 0}

    def auth_fail() -> str:
        auth_calls["n"] += 1
        raise CloneError("git fetch failed: authentication failed for GitHub repository")

    with pytest.raises(CloneError, match="authentication failed"):
        _run_git_transient_retry(auth_fail, retries=2, sleep=sleeps.append)
    assert auth_calls["n"] == 1
    assert not clones_mod._is_transient_git_error(
        CloneError("git fetch failed: 404 not found")
    )


def test_java_stack_records_honest_skipped_checks_not_clean(tmp_path: Path) -> None:
    proj = tmp_path / "java_app"
    proj.mkdir()
    (proj / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    (proj / "Main.java").write_text("class Main {}\n", encoding="utf-8")
    tst = proj / "src" / "test" / "java"
    tst.mkdir(parents=True)
    (tst / "MainTest.java").write_text("class MainTest {}\n", encoding="utf-8")

    class _NoJavaImageSandbox:
        def available(self) -> bool:
            return True

        def image_present(self, _image: str) -> bool:
            return False

    analysis = analyze_tree(
        _settings(tmp_path),
        proj,
        deep=True,
        sandbox=_NoJavaImageSandbox(),  # type: ignore[arg-type]
    )
    names = {str(st.get("name")): st for st in analysis.steps}
    for check_name in ("java-compile:.", "java-test:.", "java-static:."):
        assert check_name in names
        assert "skipped" in names[check_name]
    assert coverage_of(analysis.steps) == 0.0


def test_defect_first_priority_ranks_secrets_and_security_above_bugs_and_lint() -> None:
    f_lint = ScanFinding(
        id=1, scan_id=1, repository_id=1, tool="ruff", rule="F401",
        severity="high", confidence="confirmed", category="lint", message="m", fingerprint="1",
    )
    f_test = ScanFinding(
        id=2, scan_id=1, repository_id=1, tool="pytest", rule="test-failure",
        severity="high", confidence="confirmed", category="test", message="m", fingerprint="2",
    )
    f_dep = ScanFinding(
        id=3, scan_id=1, repository_id=1, tool="pip-audit", rule="CVE",
        severity="medium", confidence="probable", category="dependency", message="m",
        fingerprint="3",
    )
    f_sec = ScanFinding(
        id=4, scan_id=1, repository_id=1, tool="bandit", rule="B602",
        severity="high", confidence="probable", category="security", message="m", fingerprint="4",
    )
    f_secret = ScanFinding(
        id=5, scan_id=1, repository_id=1, tool="nexus-secrets", rule="github-pat",
        severity="critical", confidence="probable", category="secret", message="m", fingerprint="5",
    )
    ordered = sorted([f_lint, f_test, f_dep, f_sec, f_secret], key=finding_priority_key)
    assert [f.id for f in ordered] == [5, 4, 2, 3, 1]


def test_sensitive_paths_blocked_and_remote_duplicate_refs_detected(
    tmp_path: Path, db: Database
) -> None:
    del tmp_path
    for bad in (
        ".env",
        "./.env",
        ".env.production",
        ".github/workflows/ci.yml",
        "keys/server.pem",
        "config/secrets/api.json",
        "prisma/migrations/001_init.sql",
        "CODEOWNERS",
        "backend/nexus/github/writer.py",
        "backend/nexus/core/policy/autonomy.py",
    ):
        assert _normalize_rel(bad) == "", f"expected {bad!r} to be blocked"
    assert _normalize_rel(".env.example") == ".env.example"
    assert _normalize_rel("tests/test_calc.py") == "tests/test_calc.py"

    skey = make_subject_key("tests", "tests/test_stats.py", "Add negative test")
    dup_br, why_br = has_prior_or_duplicate_work(
        db,
        999,
        APP,
        "sha1",
        skey,
        target_path="tests/test_stats.py",
        title="Add negative test",
        remote_open_branches=[f"nexus/improve/add-negative-test-{skey[:8]}-7"],
    )
    assert dup_br is True and why_br and "remote branch" in why_br


async def test_ai_provider_models_429_401_cooldowns_and_status_refresh(tmp_path: Path) -> None:
    assert _parse_retry_after("12.5") == 12.5
    assert _parse_retry_after("NaN") is None
    assert _parse_retry_after("-5") is None
    assert _parse_retry_after("inf") is None
    assert _parse_retry_after("bad") is None

    calls = {"groq_models": 0, "gem_models": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.groq.com" and req.url.path.endswith("/models"):
            calls["groq_models"] += 1
            return httpx.Response(
                429,
                headers={"retry-after": "45"},
                json={"error": {"message": "rate limited"}},
            )
        if req.url.host == "generativelanguage.googleapis.com" and "/models" in req.url.path:
            calls["gem_models"] += 1
            return httpx.Response(401, json={"error": {"message": "invalid key"}})
        if req.url.host == "127.0.0.1":
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
            return httpx.Response(200, json={"message": {"content": "ok"}})
        return httpx.Response(404)

    settings = _settings(tmp_path, NEXUS_CLOUD_AI_ALLOWED_REPOS=APP)
    r = AIRouter(
        settings,
        None,
        httpx.MockTransport(handler),
        slots=[
            KeySlot("gemini", 1, "gem-g1", "env", "AIza" + "x" * 35),
            KeySlot("groq", 1, "groq-g1", "env", "gsk_" + "y" * 40),
        ],
    )
    resp = await r.generate(AIRequest("t", "hi", complexity="high", privacy="public"))
    assert resp.provider == "ollama"
    cd = r.quota.cooldowns()
    assert "gem-g1" in cd
    assert "provider:groq" in cd

    # status() refreshes model lists live (bypasses any cache).
    st = await r.status()
    assert calls["groq_models"] == 2 and calls["gem_models"] == 2
    assert any(row["provider"] == "ollama" and row["healthy"] is True for row in st)


def test_contribution_report_includes_discovery_approvals_provider_usage_and_remote_proof(
    tmp_path: Path, db: Database
) -> None:
    settings = _settings(tmp_path)
    now = datetime.now(UTC)
    with db.session() as s:
        s.add(
            Repository(
                id=1,
                full_name=APP,
                name="lifecycle-app",
                owner=OWNER,
                html_url=f"https://github.com/{APP}",
                visibility="private",
                is_private=True,
                is_fork=False,
                is_archived=False,
                default_branch="main",
            )
        )
        s.flush()
        s.add(
            DiscoveryRun(
                started_at=now - timedelta(minutes=5),
                finished_at=now - timedelta(minutes=4),
                status="succeeded",
                auth_mode="env_token",
                scope="owner",
                repos_seen=12,
                repos_new=1,
                repos_missing=0,
            )
        )
        s.add(
            RepositoryScan(
                repository_id=1,
                status="succeeded",
                started_at=now - timedelta(minutes=3),
                finished_at=now - timedelta(minutes=2),
                health_score=100,
                summary={"coverage": 1.0},
            )
        )
        s.add(
            RepairJob(
                repository_id=1,
                base_sha="a" * 40,
                head_sha="b" * 40,
                branch="nexus/improve/add-check-12345678-1",
                status="awaiting_approval",
                job_kind="improvement",
                explanation="Add input check",
                branch_push_policy_snapshot={
                    "remote_verification": {
                        "remote_verified": True,
                        "remote_sha": "b" * 40,
                        "diff_matched": True,
                    }
                },
            )
        )
        s.add(
            Approval(
                kind="open_pr",
                repository=APP.lower(),
                subject_id=1,
                pin="b" * 40,
                branch="nexus/improve/add-check-12345678-1",
                risk_tier="low",
                title="Open PR for input check",
                requested_by="repair",
                expires_at=now + timedelta(days=7),
                status="pending",
            )
        )
        s.add(
            AIUsage(
                created_at=now - timedelta(minutes=1),
                provider="groq",
                model="openai/gpt-oss-120b",
                quota_group="groq-org-02",
                task="improvement_patch",
                ok=False,
                status_code=429,
                error=f"rate limited {FAKE_TOKEN}",
            )
        )

    rep = build_contribution_report(
        db,
        settings,
        since=now - timedelta(hours=1),
        until=now + timedelta(seconds=10),
    )
    assert len(rep.repositories_discovered) == 1
    assert rep.repositories_discovered[0]["repos_seen"] == 12
    assert rep.scan_counts == {"succeeded": 1}
    assert len(rep.pending_approvals) == 1
    assert rep.pushed_branches[0]["remote_verified"] is True
    assert rep.provider_usage[0]["failed_calls"] == 1
    assert FAKE_TOKEN not in json.dumps(rep.to_dict())

    md = render_markdown(rep)
    assert "## Repositories discovered" in md
    assert "remote_verified=True" in md
    assert "## Pending approvals" in md
    assert "## AI provider usage" in md
    assert FAKE_TOKEN not in md

    summary = render_notification_summary(rep)
    assert "[verified]" in summary
