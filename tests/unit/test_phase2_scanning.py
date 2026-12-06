import json
from pathlib import Path

import pytest

from nexus.config import Settings
from nexus.db.session import Database
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import DockerSandbox, SandboxLimits, StepResult
from nexus.intelligence.findings import Finding, health_score
from nexus.intelligence.profile import NodeProject, PythonProject, build_profile
from nexus.intelligence.scanners import (
    node_steps,
    parse_bandit,
    parse_eslint,
    parse_node_test,
    parse_npm_audit,
    parse_pytest,
    parse_ruff,
    parse_tsc,
    python_steps,
)
from nexus.intelligence.secrets_scan import scan_secrets
from nexus.workspace.clones import CloneError, clone_dir
from tests.conftest import FAKE_TOKEN


def step(stdout: str = "", exit_code: int = 0, stderr: str = "", name: str = "x:.",
         timed_out: bool = False) -> StepResult:
    return StepResult(name, exit_code, stdout, stderr, timed_out, 1.0, False)


# ------------------------------------------------------------------ sandbox
class RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_kw: object) -> ProcessResult:
        self.calls.append(list(args))
        return ProcessResult(tuple(args), 0, "ok", "")


def test_sandbox_step_is_hardened() -> None:
    runner = RecordingRunner()
    box = DockerSandbox(SandboxLimits(cpus=1.5, memory="2g", timeout_s=30), runner=runner)
    box.run_step("vol", "test", "python:3", "echo hi", network=False)
    args = runner.calls[-1]
    joined = " ".join(args)
    assert "--user 10001:10001" in joined
    assert "--cap-drop ALL" in joined
    assert "no-new-privileges" in joined
    assert "--read-only" in args
    assert "--network none" in joined
    assert "--cpus 1.5" in joined and "--memory 2g" in joined
    assert "docker.sock" not in joined
    # no host bind mounts during code execution
    assert "type=bind" not in joined


def test_sandbox_install_step_uses_network() -> None:
    runner = RecordingRunner()
    DockerSandbox(runner=runner).run_step("vol", "i", "img", "pip install x", network=True)
    assert "--network bridge" in " ".join(runner.calls[-1])


def test_prepare_mounts_source_read_only(tmp_path: Path) -> None:
    runner = RecordingRunner()
    DockerSandbox(runner=runner).prepare(tmp_path, "img")
    prepare = next(c for c in runner.calls if "cp -a /src/. /work/" in " ".join(c))
    joined = " ".join(prepare)
    assert "dst=/src,readonly" in joined
    assert "--network none" in joined
    assert "rm -rf /work/.git" in joined


def test_timeout_kills_container() -> None:
    class SlowRunner(RecordingRunner):
        def __call__(self, args: list[str], **kw: object) -> ProcessResult:
            self.calls.append(list(args))
            if args[1] == "run":
                return ProcessResult(tuple(args), -1, "", "", timed_out=True)
            return ProcessResult(tuple(args), 0, "", "")

    runner = SlowRunner()
    result = DockerSandbox(runner=runner).run_step("v", "t", "img", "sleep 999", network=False)
    assert result.timed_out
    assert runner.calls[-1][1] == "kill"


# ---------------------------------------------------------------- scanners
def test_scripts_quote_repository_controlled_paths() -> None:
    evil = PythonProject(path="x; rm -rf /", manager="pip", requirement_files=["a b.txt"],
                         has_tests=True)
    steps = python_steps(evil, run_tests=True)
    ruff = next(st for st in steps if st.name.startswith("ruff:"))
    assert "'x; rm -rf /'" in ruff.script
    deps = next(st for st in steps if st.name.startswith("python-deps:"))
    assert "-r 'a b.txt'" in deps.script
    for st in steps:
        assert " x; rm -rf / " not in st.script  # never unquoted
    node = NodeProject(path="$(curl evil)", package_manager="npm", has_lockfile=True)
    for st in node_steps(node, deep=True):
        assert "'$(curl evil)'" in st.script


def test_python_dependency_failure_only_skips_tests() -> None:
    project = PythonProject(path="", manager="pip", requirement_files=["requirements.txt"],
                            has_tests=True)
    steps = python_steps(project, run_tests=True)
    tools = next(st for st in steps if st.name.startswith("python-tools:"))
    deps = next(st for st in steps if st.name.startswith("python-deps:"))
    assert tools.group != deps.group and tools.required and deps.required
    by_group = {st.name.split(":")[0]: st.group for st in steps}
    assert by_group["ruff"] == by_group["bandit"] == by_group["pip-audit"] == tools.group
    assert by_group["pytest"] == deps.group
    assert "requirements.txt" not in tools.script  # tools never wait on project deps


def test_node_install_never_runs_lifecycle_scripts() -> None:
    for pm in ("npm", "pnpm", "yarn"):
        node = NodeProject(path="", package_manager=pm, has_lockfile=True)
        install = node_steps(node, deep=False)[0]
        assert install.network and "--ignore-scripts" in install.script


def test_code_execution_steps_are_offline() -> None:
    node = NodeProject(path="", package_manager="npm", has_lockfile=True, has_typescript=True,
                       has_tsconfig=True, has_eslint=True, test_runner="vitest",
                       scripts={"build": "next build", "test": "vitest"})
    for st in node_steps(node, deep=True):
        if any(k in st.name for k in ("tsc", "eslint", "node-test", "node-build")):
            assert st.network is False


def test_parse_ruff_confidence_levels() -> None:
    out = json.dumps([
        {"code": "E999", "message": "SyntaxError", "filename": "/work/a.py",
         "location": {"row": 3}},
        {"code": "F821", "message": "Undefined name `x`", "filename": "/work/b.py",
         "location": {"row": 1}},
        {"code": "F401", "message": "unused import", "filename": "/work/c.py",
         "location": {"row": 1}},
    ])
    f = parse_ruff(step(out), "")
    assert [(x.confidence, x.path) for x in f] == [
        ("confirmed", "a.py"), ("probable", "b.py"), ("smell", "c.py")]


def test_parse_bandit() -> None:
    out = json.dumps({"results": [
        {"test_id": "B602", "issue_severity": "HIGH", "issue_confidence": "HIGH",
         "filename": "/work/x.py", "line_number": 9, "issue_text": "shell=True"},
        {"test_id": "B311", "issue_severity": "LOW", "issue_confidence": "HIGH",
         "filename": "/work/y.py", "line_number": 1, "issue_text": "random"}]})
    f = parse_bandit(step(out), "")
    assert f[0].confidence == "probable" and f[0].severity == "high"
    assert f[1].confidence == "smell"


def test_parse_tsc() -> None:
    out = "src/app.tsx(12,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    f = parse_tsc(step(out, 2), "web")
    assert f[0].confidence == "confirmed" and f[0].path == "web/src/app.tsx" and f[0].line == 12


def test_parse_eslint_bug_rule_vs_style() -> None:
    out = "noise " + json.dumps([{"filePath": "/work/a.js", "messages": [
        {"ruleId": "no-undef", "severity": 2, "message": "x is not defined", "line": 2},
        {"ruleId": "semi", "severity": 2, "message": "Missing semicolon", "line": 3}]}])
    f = parse_eslint(step(out), "")
    assert [x.confidence for x in f] == ["probable", "smell"]


def test_parse_eslint_file_outside_tsconfig_is_a_config_gap_not_broken_code() -> None:
    msg = ("Parsing error: \"parserOptions.project\" has been provided for"
           " @typescript-eslint/parser. The file was not found in any of the provided"
           " project(s): vitest.config.ts")
    out = json.dumps([{"filePath": "/work/apps/api/vitest.config.ts", "messages": [
        {"ruleId": None, "fatal": True, "severity": 2, "message": msg, "line": 0},
        {"ruleId": None, "fatal": True, "severity": 2, "message": "Unexpected token", "line": 3}]}])
    gap, broken = parse_eslint(step(out), "")
    assert (gap.rule, gap.severity, gap.confidence, gap.category) == (
        "outside-tsconfig", "low", "probable", "lint")
    assert (broken.rule, broken.severity, broken.confidence) == ("parse-error", "high", "confirmed")


def test_parse_npm_audit_ignores_low() -> None:
    out = json.dumps({"vulnerabilities": {
        "next": {"severity": "critical", "range": "<15.2", "fixAvailable": True},
        "debug": {"severity": "low", "range": "*", "fixAvailable": False}}})
    f = parse_npm_audit(step(out), "")
    assert len(f) == 1 and f[0].severity == "critical" and f[0].category == "dependency"


def test_parse_pytest_outcomes() -> None:
    assert parse_pytest(step("", 0), "") == []
    assert parse_pytest(step("", 5), "") == []  # no tests
    failed = parse_pytest(step("FAILED tests/test_a.py::test_x - assert 1 == 2\n", 1), "")
    assert failed[0].path == "tests/test_a.py" and failed[0].category == "test"
    assert parse_pytest(step("", 2), "")[0].rule == "exit-2"
    assert parse_pytest(step("", -1, timed_out=True), "")[0].rule == "timeout"


def test_tool_output_is_redacted() -> None:
    out = json.dumps([{"code": "F821", "message": f"name {FAKE_TOKEN}", "filename": "a.py",
                       "location": {"row": 1}}])
    assert FAKE_TOKEN not in parse_ruff(step(out), "")[0].message


# ---------------------------------------------------------------- secrets
def test_secret_scan_reports_location_not_value(tmp_path: Path) -> None:
    (tmp_path / "config.py").write_text(f"TOKEN = '{FAKE_TOKEN}'\n", encoding="utf-8")
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("A=\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text(FAKE_TOKEN, encoding="utf-8")
    (tmp_path / "docs.md").write_text("key: AIzaYOUR_API_KEY_HERE_xxxxxxxxxxxxxxxxxxxxx",
                                      encoding="utf-8")
    findings = scan_secrets(tmp_path)
    rules = sorted((f.rule, f.path) for f in findings)
    assert rules == [("committed-env-file", ".env"), ("github-token", "config.py")]
    assert all(FAKE_TOKEN not in f.message for f in findings)


# ---------------------------------------------------------------- profile
def test_profile_detects_node_and_python(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(json.dumps({
        "scripts": {"build": "next build", "test": "vitest run"},
        "dependencies": {"next": "15"}, "devDependencies": {"typescript": "5", "vitest": "3",
                                                            "eslint": "9"}}), encoding="utf-8")
    (tmp_path / "web" / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (tmp_path / "web" / "tsconfig.json").write_text("{}", encoding="utf-8")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (tmp_path / "api" / "test_main.py").write_text("def test_x(): pass\n", encoding="utf-8")
    profile = build_profile(tmp_path)
    node = profile.node[0]
    assert (node.path, node.package_manager, node.test_runner) == ("web", "pnpm", "vitest")
    assert node.has_typescript and node.has_tsconfig and node.has_eslint
    py = profile.python[0]
    assert py.path == "api" and py.has_tests and py.requirement_files == ["api/requirements.txt"]
    assert "dep:fastapi" in profile.signals


def test_health_score() -> None:
    assert health_score([]) == 100
    smell = Finding("ruff", "F401", "low", "smell", "lint", "m")
    assert health_score([smell] * 50) == 100
    bad = Finding("tsc", "TS2322", "high", "confirmed", "type", "m", "a.ts", 1)
    assert health_score([bad]) == 88
    assert health_score([bad] * 10) == 70  # one noisy rule capped at 30


def test_clone_dir_rejects_traversal(tmp_path: Path) -> None:
    assert clone_dir(tmp_path, "o/r").name == "o__r"
    for bad in ("../x", "o/../../x", "o/r;rm", "o r/x"):
        with pytest.raises(CloneError):
            clone_dir(tmp_path, bad)


def test_secret_scan_skips_documentation_database_urls(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text(
        'DATABASE_URL="postgresql://user:password@localhost:5432/app"\n', encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "DATABASE_URL=postgres://admin:${DB_PASSWORD}@host/db\n", encoding="utf-8")
    (tmp_path / "deploy.ts").write_text(
        "const url = 'postgres://svc:Zq8vLm2Tq9xR@db.internal:5432/prod'\n", encoding="utf-8")
    findings = scan_secrets(tmp_path)
    assert [(f.rule, f.path) for f in findings] == [("postgres-url-with-password", "deploy.ts")]
    assert all("Zq8vLm2Tq9xR" not in f.message for f in findings)


def test_prisma_client_is_generated_before_type_checks(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"@prisma/client": "5"},
        "devDependencies": {"prisma": "5", "typescript": "5"}}), encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma" / "schema.prisma").write_text("", encoding="utf-8")
    node = build_profile(tmp_path).node[0]
    assert node.prisma_schema == "prisma/schema.prisma"
    names = [s.name for s in node_steps(node, deep=False)]
    gen = names.index("prisma-generate:.")
    assert names.index("node-install:.") < gen < names.index("tsc:.")
    step = node_steps(node, deep=False)[gen]
    assert step.required and step.network and not step.analysis
    assert NodeProject(path="", package_manager="npm", has_lockfile=True).prisma_schema is None


def test_node_test_needing_a_database_is_environment_not_defect() -> None:
    db = parse_node_test(step("PrismaClientInitializationError: Can't reach database server "
                              "at `localhost:5432`", exit_code=1), "")
    assert [(f.rule, f.confidence, f.category) for f in db] == [
        ("needs-external-service", "info", "environment")]
    real = parse_node_test(step("AssertionError: expected 3 to equal 4", exit_code=1), "")
    assert [(f.rule, f.confidence) for f in real] == [("test-failure", "probable")]


# ------------------------------------------------------------------ corepack / empty repos
def test_corepack_install_directory_exists_before_enable() -> None:
    """corepack fails with ENOENT when --install-directory does not exist (seen on every pnpm
    repository before this fix: install exited 1 in under a second, coverage 0)."""
    for pm in ("pnpm", "yarn"):
        script = node_steps(NodeProject(path="", package_manager=pm, has_lockfile=True),
                            deep=False)[0].script
        mkdir = script.index("mkdir -p /work/.nexus/bin")
        assert mkdir < script.index("corepack enable --install-directory /work/.nexus/bin")
        assert script.index("corepack enable") < script.index(f"/work/.nexus/bin/{pm} install")


def _empty_repo_db(tmp_path: Path, size_kb: int) -> tuple[Settings, Database]:
    from nexus.db.models import Repository
    from tests.unit.test_repair import settings_for

    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    with db.session() as s:
        s.add(Repository(id=7, full_name="o/blank", name="blank", owner="o", html_url="x",
                         visibility="private", is_private=True, is_fork=False,
                         is_archived=False, default_branch="main", size_kb=size_kb))
    return settings, db


def _clone_fails(*_a: object, **_k: object) -> None:
    raise CloneError("git clone failed: Cloning into 'x'...\n"
                     "fatal: Remote branch main not found in upstream origin")


def test_empty_repository_is_reported_empty_not_failed(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus.db.models import Repository
    from nexus.intelligence import scan_service

    settings, db = _empty_repo_db(tmp_path, size_kb=0)
    monkeypatch.setattr(scan_service, "ensure_clone", _clone_fails)
    report = scan_service.scan_repository(settings, db, "o/blank")
    assert report.status == "empty" and report.health_score is None
    assert "no commits" in (report.error or "")
    with db.session() as s:
        repo = s.get(Repository, 7)
        # checked, so the daily planner rotates past it
        assert repo is not None and repo.last_scanned_at is not None


def test_clone_failure_of_a_non_empty_repository_is_still_a_failure(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus.db.models import Repository
    from nexus.intelligence import scan_service

    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    monkeypatch.setattr(scan_service, "ensure_clone", _clone_fails)
    report = scan_service.scan_repository(settings, db, "o/blank")
    assert report.status == "failed" and "Remote branch" in (report.error or "")
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None and repo.last_scanned_at is None


def test_install_network_timeout_is_environment_info_with_the_real_error() -> None:
    from nexus.intelligence.scanners import _deps_parser

    noisy = "\n".join(["Progress: resolved 460, reused 0, downloaded 456, added 456"] * 50
                      + ["[WARN] Request took 27207ms: https://registry.npmjs.org/react",
                         "[23] The operation was aborted due to timeout"])
    found = _deps_parser("node")(step(noisy, exit_code=1, name="node-install:."), "")
    assert [(f.rule, f.confidence) for f in found] == [("dependency-install-network", "info")]
    assert "aborted due to timeout" in found[0].evidence and "Progress:" not in found[0].evidence
    real = _deps_parser("node")(step("ERR_PNPM_OUTDATED_LOCKFILE  lockfile is stale",
                                     exit_code=1, name="node-install:."), "")
    assert [(f.rule, f.confidence) for f in real] == [("dependency-install-failed", "probable")]
    assert "OUTDATED_LOCKFILE" in real[0].evidence


def test_installs_tolerate_slow_registries() -> None:
    from nexus.intelligence.profile import NodeProject
    from nexus.intelligence.scanners import _pm_install

    for pm in ("pnpm", "npm"):
        cmd = _pm_install(NodeProject(path="", package_manager=pm, has_lockfile=True))
        assert "--ignore-scripts" in cmd
        # config env vars for every pnpm generation; no version-specific CLI flags (pnpm 12
        # rejects --fetch-retries)
        assert "pnpm_config_fetch_timeout=600000" in cmd
        assert "npm_config_fetch_timeout=600000" in cmd
        assert "--fetch-" not in cmd and "--network-concurrency" not in cmd
        assert cmd.index("export ") < cmd.index("--ignore-scripts")


def test_pnpm_workspace_members_are_installed_by_the_root(tmp_path: Path) -> None:
    from nexus.intelligence.scan_service import plan_steps

    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - apps/*\n", encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"scripts": {"test": "pnpm -r test"}}',
                                           encoding="utf-8")
    (tmp_path / "apps" / "web").mkdir(parents=True)
    (tmp_path / "apps" / "web" / "package.json").write_text(
        '{"dependencies": {"shared": "workspace:*"}, "devDependencies": {"typescript": "5",'
        ' "eslint": "9"}}', encoding="utf-8")
    (tmp_path / "apps" / "web" / "tsconfig.json").write_text("{}", encoding="utf-8")
    profile = build_profile(tmp_path)
    root, web = profile.node
    assert (root.path, root.workspace_member) == ("", False)
    assert (web.path, web.workspace_member, web.package_manager) == ("apps/web", True, "pnpm")
    steps = plan_steps([], profile.node, deep=False)
    names = [st.name for st in steps]
    assert names[0] == "node-install:." and "node-install:apps/web" not in names
    member = [st for st in steps if st.name.endswith(":apps/web")]
    assert member and all(st.group == "node:." for st in member)  # root install gates them
    test_step = next(st for st in steps if st.name == "node-test:.")
    assert "/work/.nexus/bin" in test_step.script  # `pnpm` inside package scripts resolves
    eslint = next(st for st in steps if st.name == "eslint:apps/web")
    assert "--ignore-pattern '.nexus/**'" in eslint.script


def test_standalone_subprojects_still_install_themselves(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "web" / "package-lock.json").write_text("{}", encoding="utf-8")
    assert [n.workspace_member for n in build_profile(tmp_path).node] == [False, False]


def test_prisma_cli_and_client_major_mismatch_is_a_finding_not_a_broken_step(
        tmp_path: Path) -> None:
    from nexus.intelligence.scanners import static_node_findings

    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma" / "schema.prisma").write_text("model A { id Int @id }", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        '{"dependencies": {"@prisma/client": "^7.10.0"}, "devDependencies": '
        '{"prisma": "8.0.0-rc.13", "typescript": "5"}}', encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    node = build_profile(tmp_path).node[0]
    names = [s.name for s in node_steps(node, deep=False)]
    assert "prisma-generate:." not in names and "tsc:." in names  # no Prisma-8 `generate`
    [finding] = static_node_findings(node)
    assert (finding.rule, finding.confidence, finding.path) == (
        "prisma-version-mismatch", "probable", "package.json")
    assert "contract emit" in finding.evidence
    node.prisma_versions["prisma"] = "^7.2.0"
    assert static_node_findings(node) == []
    assert "prisma-generate:." in [s.name for s in node_steps(node, deep=False)]


def test_workspace_setup_steps_run_before_any_check(tmp_path: Path) -> None:
    from nexus.intelligence.scan_service import plan_steps

    (tmp_path / "pnpm-workspace.yaml").write_text("packages: ['apps/*', 'packages/*']",
                                                  encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    worker, database = tmp_path / "apps" / "worker", tmp_path / "packages" / "database"
    for d in (worker, database):
        d.mkdir(parents=True)
    (worker / "package.json").write_text('{"devDependencies": {"typescript": "5"}}',
                                         encoding="utf-8")
    (worker / "tsconfig.json").write_text("{}", encoding="utf-8")
    (database / "prisma").mkdir()
    (database / "prisma" / "schema.prisma").write_text("", encoding="utf-8")
    (database / "package.json").write_text(
        '{"dependencies": {"@prisma/client": "^6.2.1"}, "devDependencies": {"prisma": "^6.2.1"}}',
        encoding="utf-8")
    names = [st.name for st in plan_steps([], build_profile(tmp_path).node, deep=False)]
    assert names.index("node-install:.") < names.index("prisma-generate:packages/database")
    assert names.index("prisma-generate:packages/database") < names.index("tsc:apps/worker")


def test_tool_output_colour_codes_never_reach_findings() -> None:
    from nexus.intelligence.scanners import _msg

    esc = chr(27)
    raw = f"{esc}[90m {esc}[2m❯{esc}[22m Object.<anonymous> src/db.ts:3{esc}[39m"
    assert _msg(raw) == "❯ Object.<anonymous> src/db.ts:3"


def test_cli_output_never_crashes_on_characters_the_console_lacks() -> None:
    import io

    from nexus.cli import safe_output

    piped = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    safe_output(piped)
    piped.write("finding: ❯ Object.<anonymous>\n")  # cp1252 has no ❯
    piped.flush()
    assert piped.buffer.getvalue().decode("utf-8").startswith("finding: ❯")  # type: ignore[attr-defined]


def test_vendor_prefixed_placeholder_passwords_are_placeholders() -> None:
    from nexus.intelligence.secrets_scan import is_placeholder

    rule = "postgres-url-with-password"
    # Neon-style example URLs with a placeholder word behind the real `npg_` prefix
    # (found in qraftly's .env.example, which the scanner had flagged as probable)
    assert is_placeholder(rule, "postgresql://neondb_owner:npg_password@ep-x.neon.tech/db")
    assert is_placeholder(rule, "postgresql://neondb_owner:NPG_secret@ep-x.neon.tech/db")
    # a generated-looking password behind the prefix is still a secret
    assert not is_placeholder(rule, "postgresql://neondb_owner:npg_Q7rT2xLm9KpW@ep-x.neon.tech/db")
    assert not is_placeholder(rule, "postgresql://app:hunter2hunter@prod/db")
