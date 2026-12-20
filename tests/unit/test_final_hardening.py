"""Regression tests for final hardening: AI router, Java sandbox, push verify,
improvements, scheduling drift checks, and isolated notifications."""

from __future__ import annotations

import base64
import smtplib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from nexus import audit
from nexus.ai.keys import KeySlot
from nexus.ai.models import AIRequest
from nexus.ai.router import AIRouter
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, WritePolicy
from nexus.db.models import (
    AIUsage,
    AuditLog,
    NotificationDelivery,
    OperationIntent,
    RepairJob,
    Repository,
)
from nexus.db.session import Database
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import JAVA_IMAGE, StepResult
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient
from nexus.github.writer import GitHubWriter
from nexus.intelligence.coverage import coverage_of, coverage_report
from nexus.intelligence.profile import build_profile
from nexus.intelligence.scan_service import analyze_tree
from nexus.intelligence.scanners import (
    java_steps,
    parse_java_compile,
    parse_java_test,
    static_java_findings,
)
from nexus.notify import channels as channels_mod
from nexus.notify.service import Category, Event, Severity, deliver_pending, notify
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, apply_edits
from nexus.repair.improvements import (
    ImprovementCandidate,
    has_prior_or_duplicate_work,
    make_subject_key,
    validate_meaningful_improvement_diff,
)
from nexus.repair.verification import build_check_profile, build_verification_evidence
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote

pytestmark = pytest.mark.anyio
APP = f"{OWNER}/hardening-app"


def _settings(tmp_path: Path, **extra: str) -> Settings:
    return Settings.load(
        root=tmp_path,
        env={
            "NEXUS_GITHUB_OWNER": OWNER,
            "NEXUS_DATA_DIR": str(tmp_path / "data"),
            "NEXUS_SCAN_ALLOWLIST": "hardening-app",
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


def _seed_job(
    tmp_path: Path,
    db: Database,
    base_sha: str,
    orig_files: dict[str, str],
    edits: list[Edit],
) -> tuple[int, Any]:
    work = tmp_path / "seed_patch"
    work.mkdir(parents=True, exist_ok=True)
    for rel, txt in orig_files.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    patch = apply_edits(work, edits)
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
        changed_paths=[c.path for c in patch.changes],
    )
    assert ok, probs
    with db.session() as s:
        if s.get(Repository, 201) is None:
            s.add(
                Repository(
                    id=201,
                    full_name=APP,
                    name="hardening-app",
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
            repository_id=201,
            base_sha=base_sha,
            job_kind="improvement",
            status="proposed",
            subject_key="feed1234abcd5678",
            benefit="Improve input handling and remove dead file cleanly.",
            explanation="Apply verified patch to app.py",
            risk_tier="low",
            risk_reasons=["small scoped change"],
            diff=patch.diff,
            diff_hash=patch.diff_hash,
            patch=dict(patch.contents),
            change_stats={"files": len(patch.changes), "lines": 2},
            verification=ev,
            gate={"category": "reliability", "title": "Guard zero input", "target_path": "app.py"},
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
        return job.id, patch


# ------------------------------------------------------------------ 1. Cloud AI router hardening
async def test_ai_router_records_empty_text_and_caps_model_outage_across_slots(
    tmp_path: Path, db: Database
) -> None:
    calls = {"gem_gen": 0, "groq_gen": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "generativelanguage.googleapis.com":
            if "/models" in req.url.path and req.method == "GET":
                return httpx.Response(200, json={"models": [
                    {"name": "models/gemini-4-hydrogen",
                     "supportedGenerationMethods": ["generateContent"]},
                ]})
            calls["gem_gen"] += 1
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        if req.url.host == "api.groq.com":
            if req.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}]})
            calls["groq_gen"] += 1
            return httpx.Response(200, json={
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 16},
            })
        if req.url.host == "127.0.0.1":
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
            return httpx.Response(200, json={"message": {"content": "LOCAL_OK"}, "eval_count": 3})
        return httpx.Response(404)

    settings = _settings(
        tmp_path,
        NEXUS_CLOUD_AI_ALLOWED_REPOS=APP,
        GEMINI_MODEL_DEEP="gemini-4-hydrogen",
        GEMINI_MODEL_FAST="gemini-4-hydrogen",
        GROQ_MODEL_DEEP="openai/gpt-oss-120b",
        GROQ_MODEL_FAST="openai/gpt-oss-120b",
    )
    slots = [
        KeySlot("gemini", i, f"gem-p{i}", "env", "AIza" + str(i) * 35)
        for i in range(1, 6)
    ] + [KeySlot("groq", 2, "groq-o2", "env", "gsk_" + "2" * 40)]
    r = AIRouter(settings, db, httpx.MockTransport(handler), slots=slots)
    resp = await r.generate(AIRequest("probe", "hi", complexity="high", privacy="private"),
                            repo=APP)
    assert resp.provider == "ollama" and resp.text == "LOCAL_OK"
    # Capped at 2 attempts on the same failing (gemini, gemini-4-hydrogen) instead of all 5 slots!
    assert calls["gem_gen"] == 2
    assert calls["groq_gen"] == 1
    with db.session() as s:
        usage = list(s.scalars(select(AIUsage).order_by(AIUsage.id)))
    assert any(u.provider == "groq" and u.ok is False and "empty text" in (u.error or "")
               and u.output_tokens == 16 for u in usage)
    assert any(u.provider == "ollama" and u.ok is True for u in usage)


async def test_ai_router_skips_remaining_slots_immediately_on_404_model(tmp_path: Path) -> None:
    calls = {"gem_gen": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "generativelanguage.googleapis.com":
            if "/models" in req.url.path and req.method == "GET":
                return httpx.Response(200, json={"models": [
                    {"name": "models/gemini-2.5-pro",
                     "supportedGenerationMethods": ["generateContent"]},
                ]})
            calls["gem_gen"] += 1
            return httpx.Response(404, json={"error": {"message": "model retired"}})
        if req.url.host == "127.0.0.1":
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
            return httpx.Response(200, json={"message": {"content": "OK"}})
        return httpx.Response(404)

    settings = _settings(tmp_path, NEXUS_CLOUD_AI_ALLOWED_REPOS=APP)
    slots = [
        KeySlot("gemini", i, f"gem-p{i}", "env", "AIza" + str(i) * 35)
        for i in range(1, 5)
    ]
    r = AIRouter(settings, None, httpx.MockTransport(handler), slots=slots)
    resp = await r.generate(AIRequest("t", "hi", complexity="high", privacy="public"))
    assert resp.provider == "ollama"
    assert calls["gem_gen"] == 1


# ------------------------------------------------------------------ 2. Java / Spring Boot sandbox
class _FakeJavaSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def __enter__(self) -> _FakeJavaSession:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def step(self, name: str, image: str, script: str, *, network: bool, **_kw: Any) -> StepResult:
        return self._handler(name, image, script, network)


class _FakeJavaSandbox:
    def __init__(self, *, docker_up: bool, image_ok: bool, handler: Any) -> None:
        self._docker_up = docker_up
        self._image_ok = image_ok
        self._handler = handler

    def available(self) -> bool:
        return self._docker_up

    def image_present(self, _image: str) -> bool:
        return self._image_ok

    def session(self, _root: Path, _image: str, **_kw: Any) -> _FakeJavaSession:
        return _FakeJavaSession(self._handler)


def _write_java_repo(root: Path, *, with_plugin: bool = False, bad_sec: bool = False) -> None:
    plugin = (
        "<build><plugins><plugin><artifactId>spotbugs-maven-plugin</artifactId>"
        "</plugin></plugins></build>"
        if with_plugin
        else ""
    )
    (root / "pom.xml").write_text(
        "<project><dependencies><dependency><artifactId>spring-boot-starter-web</artifactId>"
        f"</dependency></dependencies>{plugin}</project>\n",
        encoding="utf-8",
    )
    src = root / "src" / "main" / "java" / "com" / "example"
    tst = root / "src" / "test" / "java" / "com" / "example"
    src.mkdir(parents=True)
    tst.mkdir(parents=True)
    sec_line = (
        '@CrossOrigin(origins = "*")\n'
        'class App { void run(String cmd) throws Exception { Runtime.getRuntime().exec(cmd); } }\n'
        if bad_sec
        else "class App { int add(int a, int b) { return a + b; } }\n"
    )
    (src / "App.java").write_text(sec_line, encoding="utf-8")
    (tst / "AppTest.java").write_text("class AppTest {}\n", encoding="utf-8")


def test_java_profile_missing_image_reports_partial_and_runs_static_scan(tmp_path: Path) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    _write_java_repo(repo, bad_sec=True)
    prof = build_profile(repo)
    assert prof.java is True
    assert len(prof.java_projects) == 1
    jp = prof.java_projects[0]
    assert jp.build_tool == "maven" and jp.spring_boot is True and jp.has_tests is True

    sb = _FakeJavaSandbox(docker_up=True, image_ok=False, handler=lambda *_a: None)
    analysis = analyze_tree(_settings(tmp_path), repo, deep=True, sandbox=sb)  # type: ignore[arg-type]
    rules = {f.rule for f in analysis.findings}
    assert "java-cors-wildcard" in rules and "java-runtime-exec" in rules
    assert coverage_of(analysis.steps) == 0.0
    rep = coverage_report(analysis.steps, "partial", analysis.findings)
    assert rep["confidence"] == "low" and rep["checks"]["skipped"] == 3


def test_java_maven_sandbox_pass_and_failed_compile_or_test(tmp_path: Path) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    _write_java_repo(repo, with_plugin=True)

    def ok_handler(name: str, image: str, _script: str, network: bool) -> StepResult:
        assert image == JAVA_IMAGE
        if name.startswith("java-deps:"):
            assert network is True
        else:
            assert network is False
        return StepResult(name, 0, "BUILD SUCCESS", "", False, 0.2, network)

    sb_ok = _FakeJavaSandbox(docker_up=True, image_ok=True, handler=ok_handler)
    a_ok = analyze_tree(_settings(tmp_path), repo, deep=True, sandbox=sb_ok)  # type: ignore[arg-type]
    assert coverage_of(a_ok.steps) == 1.0
    assert a_ok.findings == []
    cp = build_check_profile(a_ok.profile)
    assert cp.profile_kind == "java"
    assert set(cp.required_names) == {"java-compile:.", "java-test:.", "java-static:.", "secrets:."}

    def fail_compile(name: str, _image: str, _script: str, network: bool) -> StepResult:
        if name.startswith("java-compile:"):
            return StepResult(
                name, 1,
                "[ERROR] /work/src/main/java/com/example/App.java:[1,10] cannot find symbol\n",
                "", False, 0.2, network,
            )
        return StepResult(name, 0, "ok", "", False, 0.1, network)

    sb_bad = _FakeJavaSandbox(docker_up=True, image_ok=True, handler=fail_compile)
    a_bad = analyze_tree(_settings(tmp_path), repo, deep=True, sandbox=sb_bad)  # type: ignore[arg-type]
    assert any(f.tool == "java-compile" and f.rule == "compile-error" for f in a_bad.findings)
    # java-test and java-static skipped because required java-compile failed.
    skipped_names = {s["name"] for s in a_bad.steps if "skipped" in s}
    assert {"java-test:.", "java-static:."} <= skipped_names
    ok, _ev, probs = build_verification_evidence(
        profile=a_bad.profile, steps=a_bad.steps, base_sha="a" * 40, diff_hash="b" * 64,
        target_fixed=True, introduced=[], also_fixed=[],
        coverage=coverage_of(a_bad.steps), baseline_coverage=1.0,
    )
    assert not ok and any("java-compile" in p for p in probs)

    # Parsers for failed tests and static findings.
    tf = parse_java_test(
        StepResult("java-test:.", 1, "[ERROR] com.example.AppTest.addsNumbers  Time elapsed\n",
                   "", False, 0.2, False),
        "",
    )
    assert len(tf) == 1 and tf[0].rule == "test-failure"
    tf_off = parse_java_test(
        StepResult(
            "java-test:.",
            1,
            "Cannot access central (https://repo.maven.apache.org/maven2) in offline mode",
            "",
            False,
            0.2,
            False,
        ),
        "",
    )
    assert len(tf_off) == 1 and tf_off[0].rule == "offline-artifact-missing"
    cf = parse_java_compile(
        StepResult("java-compile:.", 1, "BUILD FAILURE", "", False, 0.2, False), ""
    )
    assert cf and cf[0].rule == "compile-error"
    built_steps = java_steps(build_profile(repo).java_projects[0])
    assert built_steps and "MAVEN_CONFIG=/work/.nexus/m2" in built_steps[0].script
    assert "surefire-junit4" in built_steps[0].script
    assert "surefire-junit-platform" in built_steps[0].script
    assert static_java_findings(repo, build_profile(repo).java_projects[0]) == []


def test_java_gradle_project_honestly_skips_execution(tmp_path: Path) -> None:
    repo = tmp_path / "gradle_svc"
    repo.mkdir()
    (repo / "build.gradle.kts").write_text("plugins { java }\n", encoding="utf-8")
    sb = _FakeJavaSandbox(docker_up=True, image_ok=True, handler=lambda *_a: None)
    analysis = analyze_tree(_settings(tmp_path), repo, deep=True, sandbox=sb)  # type: ignore[arg-type]
    assert coverage_of(analysis.steps) == 0.0
    assert all("Gradle sandbox image" in str(s.get("skipped", "")) for s in analysis.steps)


# ------------------------------------------------------------------ 3. Remote push verification
@pytest.mark.parametrize(
    "mode",
    ["wrong_ref_sha", "wrong_parent", "extra_path", "blob_mismatch", "timeout_verify"],
)
async def test_verify_remote_push_failure_modes_fail_closed_and_block_future_writes(
    tmp_path: Path, db: Database, mode: str
) -> None:
    files = {"app.py": "def ratio(a: float, b: float) -> float:\n    return a / b\n"}
    fixed = "def ratio(a: float, b: float) -> float:\n    return 0.0 if b == 0 else a / b\n"
    remote = FakeRemote()
    base_sha = remote.add_repo(APP, files)
    settings = _settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "allow", fields={"mode": 3})
    job_id, _patch = _seed_job(
        tmp_path, db, base_sha, files, [Edit("app.py", files["app.py"], fixed)]
    )
    orig = remote.handle
    state = {"app_reads": 0}

    def fault_handler(req: httpx.Request) -> httpx.Response:
        if mode == "wrong_ref_sha" and "/git/ref/heads/nexus/" in req.url.path:
            resp = orig(req)
            if resp.status_code == 200:
                body = resp.json()
                body["object"]["sha"] = "f" * 40
                return httpx.Response(200, json=body)
            return resp
        if mode == "wrong_parent" and "/git/commits/" in req.url.path and req.method == "GET":
            resp = orig(req)
            if resp.status_code == 200 and not req.url.path.endswith(base_sha):
                body = resp.json()
                body["parents"] = [{"sha": "e" * 40}]
                return httpx.Response(200, json=body)
            return resp
        if mode == "extra_path" and "/git/trees/" in req.url.path and req.method == "GET":
            resp = orig(req)
            if resp.status_code == 200:
                body = resp.json()
                if any(e.get("path") == "app.py" and e.get("sha") != "0" for e in body["tree"]):
                    if state["app_reads"] > 0:
                        body["tree"].append({"path": "sneaky.txt", "type": "blob", "sha": "9" * 40})
                    state["app_reads"] += 1
                return httpx.Response(200, json=body)
            return resp
        if mode == "blob_mismatch" and req.url.path.endswith("/contents/app.py"):
            state["app_reads"] += 1
            if state["app_reads"] >= 3:
                return httpx.Response(200, json={
                    "encoding": "base64",
                    "content": base64.b64encode(b"tampered").decode(),
                })
        if (
            mode == "timeout_verify"
            and "/git/commits/" in req.url.path
            and req.method == "GET"
            and not req.url.path.endswith(base_sha)
        ):
            raise httpx.ReadTimeout("timed out", request=req)
        return orig(req)

    w_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    r_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with (
        GitHubWriter(w_cred, WritePolicy(settings, db), db, transport=remote.transport()) as w,
        GitHubClient(r_cred, transport=httpx.MockTransport(fault_handler)) as r,
    ):
        out = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)

    assert out.status == "uncertain", f"{mode}: got {out.status} {out.reasons}"
    with db.session() as s:
        intent = s.scalars(select(OperationIntent)).one()
        assert intent.status == "reconciliation_required"
        assert s.get(RepairJob, job_id).status == "uncertain"  # type: ignore[union-attr]
        assert not s.scalars(
            select(AuditLog).where(AuditLog.action == "contribution.pushed")
        ).all()
    assert repair_service.has_unresolved_uncertain_operations(db, APP)


async def test_verify_remote_push_deleted_file_and_truncated_tree_compare_fallback(
    tmp_path: Path, db: Database
) -> None:
    del db
    files = {"app.py": "x = 1\n", "obsolete.py": "old = 1\n"}
    remote = FakeRemote()
    base_sha = remote.add_repo(APP, files)
    child_sha = "c" * 40
    orig = remote.handle

    def with_child_commit(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/git/ref/heads/feat"):
            return httpx.Response(200, json={"object": {"sha": child_sha}})
        if req.url.path.endswith(f"/git/commits/{child_sha}"):
            base_tree = orig(
                httpx.Request("GET", f"https://api.github.com/repos/{APP}/git/commits/{base_sha}")
            ).json()["tree"]["sha"]
            return httpx.Response(200, json={
                "sha": child_sha,
                "parents": [{"sha": base_sha}],
                "tree": {"sha": base_tree},
            })
        return orig(req)

    def deleted_still_there(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/contents/obsolete.py"):
            return httpx.Response(200, json={
                "encoding": "base64",
                "content": base64.b64encode(b"old = 1\n").decode(),
            })
        return with_child_commit(req)

    r_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with GitHubClient(r_cred, transport=httpx.MockTransport(deleted_still_there)) as r:
        with pytest.raises(repair_service.RepairError, match="still exists"):
            await repair_service.verify_remote_push(
                r, APP, "feat",
                expected_base_sha=base_sha,
                expected_commit_sha=child_sha,
                expected_patch={"obsolete.py": None},
                expected_diff="",
            )

    def deleted_removed(req: httpx.Request) -> httpx.Response:
        if (
            req.url.path.endswith("/contents/obsolete.py")
            and req.url.params.get("ref") == child_sha
        ):
            return httpx.Response(404, json={"message": "Not Found"})
        return with_child_commit(req)

    async with GitHubClient(r_cred, transport=httpx.MockTransport(deleted_removed)) as r:
        ver_del = await repair_service.verify_remote_push(
            r, APP, "feat",
            expected_base_sha=base_sha,
            expected_commit_sha=child_sha,
            expected_patch={"obsolete.py": None},
            expected_diff="",
        )
    assert ver_del["remote_verified"] is True

    def truncated_tree_with_compare(req: httpx.Request) -> httpx.Response:
        if "/git/trees/" in req.url.path:
            return httpx.Response(200, json={"truncated": True, "tree": []})
        if "/compare/" in req.url.path:
            return httpx.Response(200, json={"files": [{"filename": "app.py"}]})
        if req.url.path.endswith("/contents/app.py") and req.url.params.get("ref") == child_sha:
            return httpx.Response(200, json={
                "encoding": "base64",
                "content": base64.b64encode(files["app.py"].encode()).decode(),
            })
        return with_child_commit(req)

    async with GitHubClient(
        r_cred, transport=httpx.MockTransport(truncated_tree_with_compare)
    ) as r:
        ver = await repair_service.verify_remote_push(
            r, APP, "feat",
            expected_base_sha=base_sha,
            expected_commit_sha=child_sha,
            expected_patch={"app.py": files["app.py"]},
            expected_diff="",
        )
    assert ver["remote_verified"] is True and ver["paths_verified_via"] == "compare"

    def truncated_tree_with_extra_compare(req: httpx.Request) -> httpx.Response:
        if "/git/trees/" in req.url.path:
            return httpx.Response(200, json={"truncated": True, "tree": []})
        if "/compare/" in req.url.path:
            return httpx.Response(200, json={"files": [
                {"filename": "app.py"}, {"filename": "unexpected.py"},
            ]})
        return with_child_commit(req)

    async with GitHubClient(
        r_cred, transport=httpx.MockTransport(truncated_tree_with_extra_compare)
    ) as r:
        with pytest.raises(repair_service.RepairError, match="unexpected path"):
            await repair_service.verify_remote_push(
                r, APP, "feat",
                expected_base_sha=base_sha,
                expected_commit_sha=child_sha,
                expected_patch={"app.py": files["app.py"]},
                expected_diff="",
            )

    def truncated_tree_no_compare(req: httpx.Request) -> httpx.Response:
        if "/git/trees/" in req.url.path:
            return httpx.Response(200, json={"truncated": True, "tree": []})
        if "/compare/" in req.url.path:
            return httpx.Response(404, json={"message": "Not Found"})
        return with_child_commit(req)

    async with GitHubClient(
        r_cred, transport=httpx.MockTransport(truncated_tree_no_compare)
    ) as r:
        with pytest.raises(repair_service.RepairError, match="could not verify changed paths"):
            await repair_service.verify_remote_push(
                r, APP, "feat",
                expected_base_sha=base_sha,
                expected_commit_sha=child_sha,
                expected_patch={"app.py": files["app.py"]},
                expected_diff="",
            )
    del tmp_path


async def test_commit_timeout_marks_intent_uncertain(tmp_path: Path, db: Database) -> None:
    files = {"app.py": "x = 1\n"}
    fixed = "x = 2\n"
    remote = FakeRemote()
    base_sha = remote.add_repo(APP, files)
    settings = _settings(tmp_path)
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "allow", fields={"mode": 3})
    job_id, _patch = _seed_job(tmp_path, db, base_sha, files, [Edit("app.py", "x = 1\n", fixed)])
    orig = remote.handle

    def timeout_commit(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith("/git/commits"):
            raise httpx.ReadTimeout("socket timeout", request=req)
        return orig(req)

    w_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    r_cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read")
    async with (
        GitHubWriter(w_cred, WritePolicy(settings, db), db,
                     transport=httpx.MockTransport(timeout_commit)) as w,
        GitHubClient(r_cred, transport=remote.transport()) as r,
    ):
        out = await repair_service.push_feature_branch(settings, db, job_id, writer=w, reader=r)
    assert out.status == "uncertain"
    with db.session() as s:
        assert s.scalars(select(OperationIntent)).one().status == "uncertain"


# ------------------------------------------------------------------ 4. Improvement duplicates
def test_remote_duplicate_slug_and_cosmetic_diff_rejected(tmp_path: Path, db: Database) -> None:
    skey = make_subject_key("tests", "tests/test_stats.py", "Add negative value tests")
    dup, why = has_prior_or_duplicate_work(
        db, 999, APP, "a" * 40, skey,
        target_path="tests/test_stats.py",
        title="Add negative value tests",
        remote_open_branches=["nexus/improve/add-negative-value-tests-deadbeef-12"],
    )
    assert dup is True and why and "remote branch" in why

    work = tmp_path / "imp"
    work.mkdir()
    orig = "def add(a: int, b: int) -> int:\n    return a + b\n"
    (work / "calc.py").write_text(orig, encoding="utf-8")
    patch = apply_edits(work, [Edit("calc.py", "return a + b", "# comment\n    return a + b")])
    cand = ImprovementCandidate(
        True, "maintainability", "Refactor calc", "calc.py",
        "Improve maintainability cleanly", ("calc.py",), "grounded", skey,
    )
    ok, reasons = validate_meaningful_improvement_diff(patch, cand)
    assert not ok and any("comment" in r or "reformatting" in r for r in reasons)


# ------------------------------------------------------------------ 6. Isolated notifications
def test_all_notification_channels_isolated_and_secret_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(
        tmp_path,
        NEXUS_NOTIFY_DESKTOP="true",
        NEXUS_NOTIFY_DESKTOP_MIN="WARNING",
        NEXUS_SMTP_HOST="smtp.example.test",
        NEXUS_SMTP_PORT="587",
        NEXUS_SMTP_USER="bot@example.test",
        NEXUS_NOTIFY_EMAIL_TO="owner@example.test",
        NEXUS_NOTIFY_EMAIL_MIN="ERROR",
        NEXUS_TELEGRAM_CHAT_ID="123456789",
        NEXUS_NOTIFY_TELEGRAM_MIN="ERROR",
    )
    db = Database(settings.database_url)
    db.create_all()
    fake_smtp_pw = "FAKE_SMTP_SECRET_VALUE_12345"
    fake_tg_tok = "123456:FAKE_TELEGRAM_BOT_TOKEN_ABCDEFGH"
    monkeypatch.setattr(
        channels_mod, "secret",
        lambda name: fake_smtp_pw if name == channels_mod.SMTP_PASSWORD else fake_tg_tok,
    )
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", FAKE_TOKEN)
    # Desktop notifications are Windows-only; simulate that platform in this isolated test.
    monkeypatch.setattr(channels_mod, "sys", SimpleNamespace(platform="win32"))

    seen: dict[str, Any] = {"desktop_env": None, "smtp_sent": None, "tg_url": None}

    def fake_ps_runner(cmd: list[str], env: dict[str, str], timeout_s: float) -> ProcessResult:
        del timeout_s
        seen["desktop_env"] = dict(env)
        return ProcessResult(tuple(cmd), 0, "ok", "", False)

    class FakeSMTP:
        def __init__(self, host: str, port: int) -> None:
            self.host, self.port = host, port

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def login(self, user: str, pw: str) -> None:
            assert user == "bot@example.test" and pw == fake_smtp_pw

        def send_message(self, msg: Any) -> dict[str, Any]:
            seen["smtp_sent"] = msg["Subject"]
            return {}

    def tg_ok(req: httpx.Request) -> httpx.Response:
        seen["tg_url"] = str(req.url)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    ch = {
        "desktop": channels_mod.DesktopChannel(runner=fake_ps_runner),
        "email": channels_mod.EmailChannel(settings, smtp_factory=FakeSMTP),
        "telegram": channels_mod.TelegramChannel(settings, transport=httpx.MockTransport(tg_ok)),
    }
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    nid = notify(
        db, settings,
        Event(Category.CYCLE_FAILED, Severity.ERROR, "Cycle failed", "test body",
              source="scheduler"),
        channels=ch, now=now,
    )
    assert nid is not None
    assert "NEXUS_GITHUB_TOKEN" not in (seen["desktop_env"] or {})
    assert seen["smtp_sent"] == "NEXUS ERROR: Cycle failed"
    with db.session() as s:
        ds = list(s.scalars(select(NotificationDelivery).order_by(NotificationDelivery.channel)))
    assert [(d.channel, d.status) for d in ds] == [
        ("desktop", "sent"), ("email", "sent"), ("telegram", "sent")
    ]
    assert all(fake_tg_tok not in (d.receipt or "") for d in ds)

    # Telegram network error must never leak the bot token in last_error!
    def tg_fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed {fake_tg_tok}", request=req)

    class FailSMTP(FakeSMTP):
        def login(self, user: str, pw: str) -> None:
            raise smtplib.SMTPAuthenticationError(535, b"bad auth")

    notify(
        db, settings,
        Event(Category.CYCLE_MISSED, Severity.ERROR, "Cycle missed", "missed body",
              source="scheduler"),
        channels={
            "email": channels_mod.EmailChannel(settings, smtp_factory=FailSMTP),
            "telegram": channels_mod.TelegramChannel(
                settings, transport=httpx.MockTransport(tg_fail)
            ),
        },
        now=now + timedelta(minutes=5),
    )
    with db.session() as s:
        rows = list(s.scalars(
            select(NotificationDelivery).where(NotificationDelivery.notification_id != nid)
        ))
        by_ch = {d.channel: d for d in rows}
    assert by_ch["email"].status == "failed"  # permanent 535 auth rejection
    assert by_ch["telegram"].status == "pending"  # transient retry scheduled
    assert fake_tg_tok not in (by_ch["telegram"].last_error or "")
    assert fake_smtp_pw not in (by_ch["email"].last_error or "")
    assert deliver_pending(db, settings, channels=ch, now=now + timedelta(minutes=10))["sent"] == 1


def test_api_rejects_dns_rebinding_host_header(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    settings = _settings(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    try:
        app = create_app(settings, db, health_interval_s=0)
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/health", headers={"Host": "127.0.0.1:8765"}).status_code == 200
            assert client.get("/api/health", headers={"Host": "localhost:8765"}).status_code == 200
            assert client.get("/api/health", headers={"Host": "[::1]:8765"}).status_code == 200
            bad = client.get("/api/health", headers={"Host": "evil.example"})
            assert bad.status_code == 403
            assert bad.json()["detail"] == "host not allowed"
    finally:
        db.dispose()
