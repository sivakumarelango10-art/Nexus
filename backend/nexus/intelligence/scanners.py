"""Scanner registry: build sandbox steps for a profile and parse tool output into Findings.

Tool choice follows the detected stack (docs/DECISION_LOG ADR-013):
  Python  : ruff (E9,F,B) · bandit · pip-audit · pytest (when tests exist)
  Node/TS : tsc --noEmit · eslint (when configured) · npm audit · test script · build (deep)
  All     : nexus secret scan (host, read-only)
Repository-controlled strings (directory names) are always shell-quoted.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from nexus.execution.sandbox import JAVA_IMAGE, NODE_IMAGE, PYTHON_IMAGE, StepResult
from nexus.intelligence.findings import Finding
from nexus.intelligence.profile import JavaProject, NodeProject, PythonProject
from nexus.redaction import redact

MAX_FINDINGS_PER_TOOL = 200
Parser = Callable[[StepResult, str], list[Finding]]


@dataclass
class ScanStep:
    name: str
    image: str
    script: str
    network: bool
    parser: Parser | None = None
    timeout_s: int | None = None
    required: bool = False  # if a required step fails, later steps of the same group are skipped
    group: str = ""  # steps sharing a group depend on that group's required step
    analysis: bool = True  # counts towards scan coverage (installs do not)
    cache: str | None = None  # shared dependency cache ecosystem (install steps only)
    cache_dir: str = "."  # project directory whose lockfile keys the cache
    needs: tuple[str, ...] = ()  # other groups whose required step must have succeeded
    # output that means the scanner's own tool is missing: the step is logged as skipped (not
    # run), never parsed into findings against the repository
    unavailable: str | None = None
    underlying_script: str = ""


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def _msg(text: str, limit: int = 300) -> str:
    """One line of tool output for a finding: colour codes removed, redacted, bounded."""
    return redact(" ".join(_ANSI.sub("", text).split()))[:limit]


def _rel(path: str) -> str:
    path = path.replace("\\", "/")
    return (
        path.split("/work/", 1)[1]
        if "/work/" in path
        else re.sub(r"^(?:\./)+", "", path)
    )


_NOISE = re.compile(r"^\s*(Progress:|Packages:|\[WARN\] (Request took|Tarball download)|[+\-]{3,}"
                    r"|npm (WARN|notice)|Downloading |Already up to date)")
_NETWORK = re.compile(r"ETIMEDOUT|ECONNRESET|EAI_AGAIN|ENOTFOUND|socket hang up|aborted due to "
                      r"timeout|ERR_PNPM_META_FETCH_FAIL|ERR_PNPM_FETCH_|network timeout|"
                      r"Read timed out|Temporary failure in name resolution", re.IGNORECASE)


_FAIL_SIGNAL = re.compile(
    r"^\s*(?:not ok\b|FAIL\b|✖|×|AssertionError\b|TypeError\b|ReferenceError\b|SyntaxError\b|"
    r"Error:|error:|expected\b|actual\b|code:\s*['\"]ERR_|failureType:|# fail\b)",
    re.IGNORECASE,
)


def _tail(step: StepResult, lines: int = 12) -> str:
    """The end of a step's output without progress/warning chatter, newest last."""
    text = [ln for ln in (step.stdout + "\n" + step.stderr).strip().splitlines()
            if ln.strip() and not _NOISE.match(ln)]
    return " | ".join(text[-lines:])


def _test_failure_excerpt(step: StepResult, max_lines: int = 16) -> str:
    """Prefer failing test names and assertion details over TAP summary noise."""
    lines = [ln.strip() for ln in (step.stdout + "\n" + step.stderr).splitlines()
             if ln.strip() and not _NOISE.match(ln)]
    picked: list[str] = []
    seen: set[int] = set()
    for idx, ln in enumerate(lines):
        if _FAIL_SIGNAL.search(ln):
            for pos in range(idx, min(len(lines), idx + 3)):
                if pos not in seen:
                    seen.add(pos)
                    picked.append(lines[pos])
        if len(picked) >= max_lines:
            break
    if not picked:
        return " | ".join(lines[-max_lines:])
    for ln in lines[-4:]:
        if ln not in picked and len(picked) < max_lines + 4:
            picked.append(ln)
    return " | ".join(picked[:max_lines])


# =============================================================================== Python
VENV = "/work/.nexus/venv"
PYTEST_COLLECT_START = "__NEXUS_PYTEST_COLLECT_START__"


def python_steps(project: PythonProject, run_tests: bool) -> list[ScanStep]:
    label = project.path or "."
    d = shlex.quote(label)
    pip = f"{VENV}/bin/pip install -q --disable-pip-version-check"
    tools_group, tests_group = f"py-tools:{label}", f"py-tests:{label}"
    steps = [
        # 1. Scanner tools only: small, fast, independent of the project's own dependencies.
        # Run from /tmp in isolated mode: a repository file named venv.py (or anything else on
        # the working directory's path) must not shadow the standard library here, because this
        # step may use the shared pip cache.
        ScanStep(f"python-tools:{label}", PYTHON_IMAGE,
                 f"cd /tmp && python -I -m venv {VENV} && {pip} ruff bandit pip-audit pytest"
                 + (f" {project.typecheck_tool}" if project.has_typecheck and project.typecheck_tool
                    else ""),
                 network=True, required=True, group=tools_group, analysis=False,
                 # 600 s: usually ~50 s, but scan #131 took over 300 s on a slow link right
                 # after Docker started, and that one timeout skipped lint, security and tests
                 parser=_deps_parser("python-tools"), timeout_s=600, cache="pip"),
        ScanStep(f"ruff:{label}", PYTHON_IMAGE,
                 f"{VENV}/bin/ruff check {d} --no-cache --output-format json "
                 "--select E9,F,B --extend-exclude .nexus,node_modules",
                 network=False, parser=parse_ruff, group=tools_group),
        ScanStep(f"bandit:{label}", PYTHON_IMAGE,
                 f"{VENV}/bin/bandit -r {d} -f json -q -x ./.nexus,./node_modules,./tests,./test",
                 network=False, parser=parse_bandit, group=tools_group),
    ]
    if project.has_typecheck and project.typecheck_tool in ("mypy", "pyright"):
        tc_cmd = (f"cd {d} && {VENV}/bin/mypy ." if project.typecheck_tool == "mypy"
                  else f"cd {d} && {VENV}/bin/pyright")
        steps.append(ScanStep(
            f"python-typecheck:{label}", PYTHON_IMAGE, tc_cmd,
            network=False, parser=None, group=tools_group,
        ))
    for req in project.requirement_files:
        steps.append(ScanStep(
            f"pip-audit:{req}", PYTHON_IMAGE,
            f"{VENV}/bin/pip-audit -r {shlex.quote(req)} -f json --progress-spinner off",
            network=True, parser=parse_pip_audit, timeout_s=600, group=tools_group))
    if run_tests and project.has_tests:
        # 2. Project dependencies: only needed by the test run; failure skips tests only.
        installs = [f"{pip} -r {shlex.quote(req)}" for req in project.requirement_files]
        if project.has_pyproject:
            installs.append(f"(cd {d} && {pip} .)")
        steps.append(ScanStep(
            f"python-deps:{label}", PYTHON_IMAGE, " && ".join(installs) or "true",
            network=True, required=True, group=tests_group, analysis=False,
            parser=_deps_parser("pip"), timeout_s=900))
        # pytest itself comes from the tools step: if that failed, a test run would only
        # report "No module named pytest" against the repository (seen on NEXUS, scan #131)
        steps.append(ScanStep(
            f"pytest:{label}", PYTHON_IMAGE,
            f"cd {d} && {VENV}/bin/python -m pytest -q -p no:cacheprovider --no-header "
            f"--maxfail=20 2>&1 && printf '\\n{PYTEST_COLLECT_START}\\n' "
            f"&& {VENV}/bin/python -m pytest --collect-only -q -p no:cacheprovider "
            "--no-header 2>&1", network=False, parser=parse_pytest, group=tests_group,
            needs=(tools_group,), unavailable=r"No module named ['\"]?pytest['\"]?\s*$"))
    return steps


_RUFF_CONFIRMED = re.compile(r"^E9")
_RUFF_PROBABLE = {"F821", "F822", "F823", "F632", "F701", "F702", "F704", "F706", "F707",
                  "B006", "B008", "B017", "B023", "B904"}


_JSON_LIST_TOOLS = frozenset({"ruff", "eslint"})
_JSON_DICT_TOOLS = frozenset({"bandit", "pip-audit", "npm-audit"})
_MASKED_EXIT_RE = re.compile(
    r"(?:^|[\s;|&(])--exit-zero(?:$|[\s;|&)])"
    r"|\|\|\s*(?:true|:|exit\s+0)(?:$|[\s;|&)])"
    r"|(?:^|[;&\n])\s*(?:true|:|exit\s+0|set\s+\+e)\s*(?:$|[;&\n])"
)


def has_masked_exit_command(cmd: str, *, allow_standalone: bool = True) -> bool:
    """Return True if `cmd` masks non-zero exit status (e.g. --exit-zero, ||true, ; true)."""
    text = (cmd or "").strip()
    if not text:
        return False
    if not allow_standalone and text in ("true", ":", "exit 0"):
        return True
    if text in ("true", ":", "exit 0"):
        return False
    return bool(_MASKED_EXIT_RE.search(text))


def validate_step_output(
    step: StepResult,
    script: str = "",
    *,
    underlying_script: str = "",
    analysis: bool = True,
) -> tuple[bool, str | None, bool]:
    """Check whether a step produced structurally valid, unmasked verification output."""
    allow_standalone = not analysis
    masked = has_masked_exit_command(script, allow_standalone=allow_standalone) or (
        bool(underlying_script)
        and has_masked_exit_command(underlying_script, allow_standalone=False)
    )
    if masked:
        return (
            False,
            "step command uses masked exit status (--exit-zero / || true / ; true / || :)",
            True,
        )
    if getattr(step, "cancelled", False):
        return False, "step cancelled", False
    if step.timed_out:
        return False, "step timed out", False
    if step.exit_code is None:
        return False, "missing exit code", False
    tool = step.name.split(":", 1)[0]
    raw = (step.stdout or "").strip()
    if tool in _JSON_LIST_TOOLS:
        if step.exit_code not in (0, 1):
            return False, f"{tool} exited with error code {step.exit_code}", False
        start = step.stdout.find("[")
        if not raw or start < 0:
            return False, f"{tool} produced empty or non-JSON output", False
        try:
            parsed = json.loads(step.stdout[start:])
        except ValueError:
            return False, f"{tool} produced invalid JSON output", False
        if not isinstance(parsed, list):
            return False, f"{tool} JSON output must be a list", False
        return True, None, False
    if tool in _JSON_DICT_TOOLS:
        if tool != "npm-audit" and step.exit_code not in (0, 1):
            return False, f"{tool} exited with error code {step.exit_code}", False
        start = step.stdout.find("{")
        if not raw or start < 0:
            return False, f"{tool} produced empty or non-JSON output", False
        try:
            parsed = json.loads(step.stdout[start:])
        except ValueError:
            return False, f"{tool} produced invalid JSON output", False
        if not isinstance(parsed, dict):
            return False, f"{tool} JSON output must be an object", False
        if tool == "npm-audit" and "error" in parsed:
            return False, f"npm-audit error: {parsed.get('error')}", False
        return True, None, False
    if tool == "pytest" and step.exit_code == 0 and PYTEST_COLLECT_START in script:
        if PYTEST_COLLECT_START not in (step.stdout or ""):
            return False, "pytest collection output missing from step output", False
        from nexus.repair.test_validation import parse_pytest_collected_ids

        collect_part = (step.stdout or "").split(PYTEST_COLLECT_START, 1)[1]
        _, collect_err = parse_pytest_collected_ids(collect_part)
        if collect_err:
            return False, collect_err, False
    return True, None, False


def _invalid_json_finding(tool: str, step: StepResult, msg: str) -> list[Finding]:
    if not step.stdout.strip() and step.exit_code == 0:
        return []
    return [Finding(tool, f"{tool}-execution-error", "medium", "probable", "environment",
                    _msg(f"{msg}: {_tail(step)}"), None)]


def parse_ruff(step: StepResult, _project: str) -> list[Finding]:
    try:
        items = json.loads(step.stdout or "[]")
    except ValueError:
        return _invalid_json_finding("ruff", step, "ruff failed to emit valid JSON")
    if not isinstance(items, list):
        return _invalid_json_finding("ruff", step, "ruff emitted non-list JSON")
    if step.exit_code not in (0, 1):
        return _invalid_json_finding("ruff", step, f"ruff exited with {step.exit_code}")
    out: list[Finding] = []
    for item in items[:MAX_FINDINGS_PER_TOOL]:
        code = str(item.get("code") or "syntax")
        if _RUFF_CONFIRMED.match(code) or code == "syntax":
            sev, conf = "high", "confirmed"
        elif code in _RUFF_PROBABLE:
            sev, conf = "medium", "probable"
        else:
            sev, conf = "low", "smell"
        loc = item.get("location") or {}
        out.append(Finding("ruff", code, sev, conf, "lint", _msg(str(item.get("message", ""))),
                           _rel(str(item.get("filename", ""))), loc.get("row")))
    return out


def parse_bandit(step: StepResult, _project: str) -> list[Finding]:
    try:
        data = json.loads(step.stdout or "{}")
    except ValueError:
        return _invalid_json_finding("bandit", step, "bandit failed to emit valid JSON")
    if not isinstance(data, dict):
        return _invalid_json_finding("bandit", step, "bandit emitted non-object JSON")
    if step.exit_code not in (0, 1):
        return _invalid_json_finding("bandit", step, f"bandit exited with {step.exit_code}")
    out: list[Finding] = []
    for item in (data.get("results") or [])[:MAX_FINDINGS_PER_TOOL]:
        sev = str(item.get("issue_severity", "LOW")).lower()
        conf_raw = str(item.get("issue_confidence", "LOW")).upper()
        severity = {"high": "high", "medium": "medium"}.get(sev, "low")
        confidence = "probable" if severity in ("high", "medium") and conf_raw == "HIGH" \
            else "smell"
        out.append(Finding("bandit", str(item.get("test_id", "B000")), severity, confidence,
                           "security", _msg(str(item.get("issue_text", ""))),
                           _rel(str(item.get("filename", ""))), item.get("line_number")))
    return out


def parse_pip_audit(step: StepResult, _project: str) -> list[Finding]:
    start = step.stdout.find("{")
    try:
        data = json.loads(step.stdout[start:]) if start >= 0 else {}
    except ValueError:
        return _invalid_json_finding("pip-audit", step, "pip-audit failed to emit valid JSON")
    if not isinstance(data, dict) or (step.exit_code not in (0, 1)):
        return _invalid_json_finding(
            "pip-audit", step, f"pip-audit exited with {step.exit_code}"
        )
    out: list[Finding] = []
    for dep in data.get("dependencies") or []:
        for vuln in dep.get("vulns") or []:
            fixes = ", ".join(vuln.get("fix_versions") or []) or "no fix released"
            out.append(Finding(
                "pip-audit", str(vuln.get("id", "VULN")), "medium", "probable", "dependency",
                _msg(f"{dep.get('name')} {dep.get('version')} is vulnerable; fixed in {fixes}"),
                step.name.split(":", 1)[-1], None))
    return out[:MAX_FINDINGS_PER_TOOL]


def parse_pytest(step: StepResult, project: str) -> list[Finding]:
    if step.timed_out:
        return [Finding("pytest", "timeout", "medium", "probable", "test",
                        "test suite exceeded the sandbox time limit", project or None)]
    if step.exit_code == 0 or step.exit_code == 5:  # 5 = no tests collected
        return []
    summary = _tail(step, 6)
    if step.exit_code == 1:
        failed = re.findall(r"^FAILED (\S+)", step.stdout, re.MULTILINE)
        return [Finding("pytest", "test-failure", "high", "probable", "test",
                        _msg(f"failing test {name}"), name.split("::")[0], None)
                for name in failed[:50]] or [
            Finding("pytest", "test-failure", "high", "probable", "test", _msg(summary),
                    project or None)]
    return [Finding("pytest", f"exit-{step.exit_code}", "medium", "probable", "test",
                    _msg(f"pytest could not run the suite: {summary}", limit=500),
                    project or None)]


# ================================================================================= Node
# corepack refuses an install directory that does not exist yet (ENOENT on lstat).
_COREPACK = "mkdir -p /work/.nexus/bin && corepack enable --install-directory /work/.nexus/bin && "


# Slow links: large tarballs (next, typescript, swc) need minutes, not the 60 s default. Set as
# config environment variables, never CLI flags: pnpm 11+ reads only pnpm_config_*, pnpm <= 10
# and npm read npm_config_*, and an unknown variable is ignored where an unknown flag is fatal
# (pnpm 12 rejects --fetch-retries).
_NET_ENV = ("export " + " ".join(
    f"{prefix}_config_{key}={value}" for prefix in ("pnpm", "npm")
    for key, value in (("fetch_timeout", 600000), ("fetch_retries", 5),
                       ("network_concurrency", 8))) + " && ")


def _pm_install(project: NodeProject) -> str:
    flags = "--ignore-scripts"
    if project.package_manager == "pnpm":
        return (_COREPACK + _NET_ENV +
                f"/work/.nexus/bin/pnpm install {flags} "
                + ("--frozen-lockfile" if project.has_lockfile else "--no-frozen-lockfile"))
    if project.package_manager == "yarn":
        return _COREPACK + f"/work/.nexus/bin/yarn install {flags}"
    if project.has_lockfile:
        return _NET_ENV + f"npm ci {flags} --no-audit --no-fund --loglevel=error"
    return _NET_ENV + f"npm install {flags} --no-audit --no-fund --loglevel=error"


def _run_script(project: NodeProject, script: str) -> str:
    if project.package_manager in ("pnpm", "yarn"):
        return f"/work/.nexus/bin/{project.package_manager} run {shlex.quote(script)}"
    return f"npm run {shlex.quote(script)}"


_MAJOR = re.compile(r"(\d+)")


def _major(spec: str) -> int | None:
    m = _MAJOR.search(spec)
    return int(m.group(1)) if m else None


def prisma_cli_major(project: NodeProject) -> int | None:
    return _major(project.prisma_versions.get("prisma", ""))


def static_node_findings(project: NodeProject) -> list[Finding]:
    """Manifest checks that need no execution."""
    cli = prisma_cli_major(project)
    client = _major(project.prisma_versions.get("@prisma/client", ""))
    if cli is not None and client is not None and cli != client:
        return [Finding(
            "manifest", "prisma-version-mismatch", "high", "probable", "dependency",
            f"Prisma CLI major {cli} does not match @prisma/client major {client}",
            f"{project.path}/package.json" if project.path else "package.json", None,
            evidence=_msg(f"prisma {project.prisma_versions['prisma']}, @prisma/client "
                          f"{project.prisma_versions['@prisma/client']}"
                          + ("; Prisma 8 has no `prisma generate` (it is `prisma contract "
                             "emit`), so the client is never generated" if cli >= 8 else "")))]
    return []


def _in(d: str) -> str:
    """Enter a project directory with its own, the workspace root's and corepack's binaries on
    PATH, so hoisted workspace tools and `pnpm`/`yarn` inside package scripts resolve."""
    return (f'cd {d} && export PATH="$PWD/node_modules/.bin:/work/node_modules/.bin:'
            f'/work/.nexus/bin:$PATH"')


def node_steps(project: NodeProject, deep: bool) -> list[ScanStep]:
    d = shlex.quote(project.path or ".")
    label = project.path or "."
    # a workspace member is installed by the root install; if that fails, its checks skip too
    group = "node:." if project.workspace_member else f"node:{label}"
    steps: list[ScanStep] = []
    if not project.workspace_member:
        cacheable = project.has_lockfile and project.package_manager in ("npm", "pnpm")
        steps.append(ScanStep(f"node-install:{label}", NODE_IMAGE,
                              f"cd {d} && {_pm_install(project)}", network=True, required=True,
                              parser=_deps_parser("node"), timeout_s=1200, group=group,
                              analysis=False,
                              cache=project.package_manager if cacheable else None,
                              cache_dir=label))
    if project.prisma_schema and (prisma_cli_major(project) or 0) < 8:
        # Prisma 8 replaced `generate` with `contract emit`; see static_node_findings.
        # Installs run with --ignore-scripts, so Prisma's postinstall never generates the client;
        # without it every query is typed `any` and tsc/tests report false failures.
        steps.append(ScanStep(f"prisma-generate:{label}", NODE_IMAGE,
                              f"{_in(d)} && prisma generate "
                              f"--schema {shlex.quote(project.prisma_schema)} 2>&1",
                              network=True, required=True, parser=_deps_parser("node"),
                              timeout_s=300, group=group, analysis=False))
    if (project.package_manager == "npm" and project.has_lockfile
            and not project.workspace_member):
        steps.append(ScanStep(f"npm-audit:{label}", NODE_IMAGE,
                              f"cd {d} && npm audit --json --omit=dev",
                              network=True, parser=parse_npm_audit, timeout_s=300,
                              group=group))
    if project.has_typescript and project.has_tsconfig:
        steps.append(ScanStep(f"tsc:{label}", NODE_IMAGE,
                              f"{_in(d)} && tsc --noEmit --pretty false "
                              "-p tsconfig.json 2>&1", network=False, parser=parse_tsc,
                              group=group))
    if project.has_eslint:
        # .nexus/ holds NEXUS's own venv/corepack cache inside the sandbox copy: never the
        # repository's code
        steps.append(ScanStep(f"eslint:{label}", NODE_IMAGE,
                              f"{_in(d)} && eslint . -f json --ignore-pattern '.nexus/**' "
                              "--no-error-on-unmatched-pattern 2>/dev/null",
                              network=False, parser=parse_eslint, group=group))
    if project.test_runner:
        steps.append(ScanStep(f"node-test:{label}", NODE_IMAGE,
                              f"{_in(d)} && {_run_script(project, 'test')} 2>&1",
                              network=False, parser=parse_node_test, group=group,
                              underlying_script=str(project.scripts.get("test") or "")))
    if deep and "build" in project.scripts:
        steps.append(ScanStep(f"node-build:{label}", NODE_IMAGE,
                              f"{_in(d)} && {_run_script(project, 'build')} 2>&1",
                              network=False, parser=parse_node_build, timeout_s=1200,
                              group=group,
                              underlying_script=str(project.scripts.get("build") or "")))
    return steps


_TSC_LINE = re.compile(r"^(?P<file>[^(\n]+)\((?P<line>\d+),\d+\): error (?P<code>TS\d+): "
                       r"(?P<msg>.+)$", re.MULTILINE)


def parse_tsc(step: StepResult, project: str) -> list[Finding]:
    prefix = f"{project}/" if project else ""
    out = [Finding("tsc", m["code"], "high", "confirmed", "type", _msg(m["msg"]),
                   prefix + _rel(m["file"].strip()), int(m["line"]))
           for m in _TSC_LINE.finditer(step.stdout)]
    if not out and not step.ok and "error" in step.stdout.lower():
        out.append(Finding("tsc", "tsc-failed", "medium", "probable", "type",
                           _msg(_tail(step)), project or None))
    return out[:MAX_FINDINGS_PER_TOOL]


_ESLINT_BUG_RULES = {"no-undef", "no-unreachable", "no-dupe-keys", "no-dupe-args",
                     "no-func-assign", "no-import-assign", "no-const-assign",
                     "react-hooks/rules-of-hooks", "no-self-assign", "use-isnan",
                     "valid-typeof", "no-unsafe-finally", "getter-return", "no-cond-assign"}


_OUTSIDE_TSCONFIG = "was not found in any of the provided project(s)"


def parse_eslint(step: StepResult, _project: str) -> list[Finding]:
    start = step.stdout.find("[")
    try:
        files = json.loads(step.stdout[start:]) if start >= 0 else []
    except ValueError:
        return _invalid_json_finding("eslint", step, "eslint failed to emit valid JSON")
    if step.exit_code not in (0, 1):
        return _invalid_json_finding("eslint", step, f"eslint exited with {step.exit_code}")
    out: list[Finding] = []
    for f in files:
        for m in f.get("messages") or []:
            rule = str(m.get("ruleId") or "parse-error")
            if rule == "parse-error" and _OUTSIDE_TSCONFIG in str(m.get("message")):
                # typed linting of a file its tsconfig does not include (e.g. vitest.config.ts):
                # a lint-scope gap in the configuration, not broken code
                rule, sev, conf = "outside-tsconfig", "low", "probable"
            elif rule == "parse-error" and m.get("fatal"):
                sev, conf = "high", "confirmed"
            elif rule in _ESLINT_BUG_RULES and m.get("severity") == 2:
                sev, conf = "medium", "probable"
            else:
                sev, conf = "low", "smell"
            out.append(Finding("eslint", rule, sev, conf, "lint", _msg(str(m.get("message"))),
                               _rel(str(f.get("filePath", ""))), m.get("line")))
            if len(out) >= MAX_FINDINGS_PER_TOOL:
                return out
    return out


def parse_npm_audit(step: StepResult, project: str) -> list[Finding]:
    start = step.stdout.find("{")
    try:
        data = json.loads(step.stdout[start:]) if start >= 0 else {}
    except ValueError:
        return _invalid_json_finding("npm-audit", step, "npm audit failed to emit valid JSON")
    if not isinstance(data, dict) or "error" in data:
        return _invalid_json_finding("npm-audit", step, "npm audit reported an execution error")
    out: list[Finding] = []
    for name, vuln in (data.get("vulnerabilities") or {}).items():
        sev = {"critical": "critical", "high": "high", "moderate": "medium"}.get(
            str(vuln.get("severity")), "low")
        if sev == "low":
            continue
        fix = vuln.get("fixAvailable")
        fix_text = "fix available" if fix else "no fix available"
        out.append(Finding("npm-audit", f"vuln:{name}", sev, "probable", "dependency",
                           _msg(f"{name} {vuln.get('range', '')} - {fix_text}"),
                           f"{project}/package.json" if project else "package.json", None))
    return out[:MAX_FINDINGS_PER_TOOL]


# Failures caused by what the offline sandbox deliberately lacks (databases, network services,
# native query engines) say nothing about the code: they are reported as environment info.
_NEEDS_SERVICE = re.compile(
    r"ECONNREFUSED|ENOTFOUND|EAI_AGAIN|getaddrinfo|Can't reach database server|P1001|P1017"
    r"|PrismaClientInitializationError|libquery_engine|Prisma cannot find the required"
    r"|connect ECONN|MongoServerSelectionError|Redis connection|database .* does not exist",
    re.IGNORECASE)


def parse_node_test(step: StepResult, project: str) -> list[Finding]:
    if step.ok:
        return []
    excerpt = _test_failure_excerpt(step)
    if not step.timed_out and _NEEDS_SERVICE.search(step.stdout + step.stderr):
        return [Finding("node-test", "needs-external-service", "info", "info", "environment",
                        _msg("tests need a database or network service the offline sandbox "
                             f"does not provide: {excerpt}", limit=600), project or None)]
    rule = "timeout" if step.timed_out else "test-failure"
    return [Finding("node-test", rule, "high", "probable", "test",
                    _msg(f"test script failed (offline sandbox): {excerpt}", limit=600),
                    project or None)]


def parse_node_build(step: StepResult, project: str) -> list[Finding]:
    if step.ok:
        return []
    return [Finding("node-build", "build-failure", "high", "probable", "build",
                    _msg(f"build failed in offline sandbox: {_tail(step)}", limit=500),
                    project or None)]


# ================================================================================= Java
_JAVA_STATIC_RULES: tuple[tuple[str, str, str, re.Pattern[str], str], ...] = (
    (
        "java-runtime-exec",
        "high",
        "probable",
        re.compile(r"\bRuntime\.getRuntime\(\)\.exec\s*\(|\bnew\s+ProcessBuilder\s*\("),
        "external process execution detected; validate arguments and avoid shell interpolation",
    ),
    (
        "java-object-deserialization",
        "high",
        "probable",
        re.compile(r"\bObjectInputStream\b.*\.readObject\s*\("),
        "unsafe Java deserialization via ObjectInputStream.readObject()",
    ),
    (
        "java-sql-concat",
        "high",
        "probable",
        re.compile(
            r"\b(?:executeQuery|executeUpdate|createQuery|createNativeQuery)\s*\([^)]*\+"
        ),
        "possible SQL/JPQL injection via string concatenation in query call",
    ),
    (
        "java-cors-wildcard",
        "medium",
        "probable",
        re.compile(r'@CrossOrigin\s*\([^)]*origins\s*=\s*"\*"'),
        "Spring @CrossOrigin allows wildcard origin '*'",
    ),
    (
        "java-csrf-disabled",
        "medium",
        "probable",
        re.compile(r"\.csrf\s*\(\s*\)\s*\.disable\s*\("),
        "Spring Security CSRF protection explicitly disabled",
    ),
    (
        "java-empty-trust-manager",
        "high",
        "probable",
        re.compile(r"checkServerTrusted\s*\([^)]*\)\s*\{\s*\}"),
        "TLS X509TrustManager accepts all server certificates",
    ),
)

_JAVA_SKIP_DIRS = frozenset({".git", "target", "build", ".gradle", ".nexus", "node_modules"})
_JAVA_COMPILE_ERR = re.compile(
    r"^\[ERROR\]\s+(?P<file>[^:\n]+\.(?:java|kt)):(?:\[(?P<line>\d+),\d+\]|(?P<line2>\d+):)\s*"
    r"(?P<msg>.+)$",
    re.MULTILINE,
)
_JAVA_TEST_FAIL = re.compile(
    r"^\[ERROR\]\s+(?P<cls>[A-Za-z0-9_.$]+)\.(?P<method>[A-Za-z0-9_]+)"
    r"(?:[:\s]+Time elapsed|\s+--|\s+FAILURE|\s+ERROR)",
    re.MULTILINE,
)
_JAVA_SUREFIRE_SUMMARY = re.compile(
    r"Tests run:\s*\d+,\s*Failures:\s*(?P<fail>\d+),\s*Errors:\s*(?P<err>\d+)"
)


def static_java_findings(root: object, project: JavaProject) -> list[Finding]:
    """Read-only host pattern scan for common Java/Spring Boot security issues."""
    base = Path(str(root))
    proj_root = base / project.path if project.path else base
    if not proj_root.is_dir():
        return []
    root_res = base.resolve()
    out: list[Finding] = []
    for dirpath, dirnames, filenames in os.walk(proj_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _JAVA_SKIP_DIRS)
        for name in sorted(filenames):
            if not name.endswith((".java", ".kt")):
                continue
            fp = Path(dirpath) / name
            if fp.is_symlink():
                continue
            try:
                if not fp.resolve().is_relative_to(root_res) or fp.stat().st_size > 200_000:
                    continue
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = fp.resolve().relative_to(root_res).as_posix()
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(("//", "*")):
                    continue
                for rule, sev, conf, pat, msg in _JAVA_STATIC_RULES:
                    if pat.search(line):
                        out.append(Finding(
                            "java-static", rule, sev, conf, "security", msg, rel, lineno
                        ))
                        if len(out) >= MAX_FINDINGS_PER_TOOL:
                            return out
    return out


def java_steps(project: JavaProject, *, image: str = JAVA_IMAGE) -> list[ScanStep]:
    """Isolated Docker steps for Maven Java/Spring Boot projects."""
    if project.build_tool != "maven":
        return []
    label = project.path or "."
    d = shlex.quote(label)
    group = f"java:{label}"
    m2 = "/work/.nexus/m2"
    mvn_env = f"MAVEN_CONFIG={m2}"
    mvn = f"{mvn_env} mvn -B -Dmaven.repo.local={m2} -Duser.home=/tmp"
    deps_cmd = f"mkdir -p {m2} && cd {d} && {mvn} -q dependency:go-offline"
    if project.has_tests:
        # `dependency:go-offline` omits Surefire's dynamically selected JUnit provider JARs;
        # prefetch the matching provider version found in /work/.nexus/m2 without compiling or
        # executing repository code while network access is enabled.
        deps_cmd += (
            f" && sf_ver=$(ls {m2}/org/apache/maven/plugins/maven-surefire-plugin "
            "2>/dev/null | grep -E '^[0-9]' | sort -V | tail -n 1)"
            ' && if [ -n "$sf_ver" ]; then'
            f' if [ -d {m2}/junit/junit ]; then'
            f' {mvn} -q org.apache.maven.plugins:maven-dependency-plugin:get'
            ' -Dartifact="org.apache.maven.surefire:surefire-junit4:${sf_ver}:jar"'
            " -Dtransitive=true; fi;"
            f' if [ -d {m2}/org/junit/platform ] || [ -d {m2}/org/junit/jupiter ]; then'
            f' {mvn} -q org.apache.maven.plugins:maven-dependency-plugin:get'
            ' -Dartifact="org.apache.maven.surefire:surefire-junit-platform:${sf_ver}:jar"'
            " -Dtransitive=true; fi; fi"
        )
    steps = [
        ScanStep(
            f"java-deps:{label}",
            image,
            deps_cmd,
            network=True,
            required=True,
            group=group,
            analysis=False,
            parser=_deps_parser("maven"),
            timeout_s=900,
        ),
        ScanStep(
            f"java-compile:{label}",
            image,
            f"cd {d} && {mvn} -o -DskipTests test-compile 2>&1",
            network=False,
            required=True,
            group=group,
            analysis=True,
            parser=parse_java_compile,
            timeout_s=600,
        ),
    ]
    if project.has_tests:
        steps.append(ScanStep(
            f"java-test:{label}",
            image,
            f"cd {d} && {mvn} -o test 2>&1",
            network=False,
            group=group,
            analysis=True,
            parser=parse_java_test,
            timeout_s=900,
        ))
    if project.has_static_plugin and project.static_tool in ("spotbugs", "checkstyle", "pmd"):
        goal = (
            "spotbugs:check" if project.static_tool == "spotbugs"
            else "checkstyle:check" if project.static_tool == "checkstyle"
            else "pmd:check"
        )
        steps.append(ScanStep(
            f"java-static:{label}",
            image,
            f"cd {d} && {mvn} -o {goal} 2>&1",
            network=False,
            group=group,
            analysis=True,
            parser=parse_java_static,
            timeout_s=600,
        ))
    return steps


def parse_java_compile(step: StepResult, project: str) -> list[Finding]:
    if step.ok:
        return []
    out: list[Finding] = []
    for m in _JAVA_COMPILE_ERR.finditer(step.stdout + "\n" + step.stderr):
        line_str = m.group("line") or m.group("line2")
        lineno = int(line_str) if line_str and line_str.isdigit() else None
        out.append(Finding(
            "java-compile",
            "compile-error",
            "high",
            "confirmed",
            "build",
            _msg(m.group("msg")),
            _rel(m.group("file")),
            lineno,
        ))
        if len(out) >= MAX_FINDINGS_PER_TOOL:
            return out
    if not out:
        rule = "timeout" if step.timed_out else "compile-error"
        out.append(Finding(
            "java-compile",
            rule,
            "high",
            "probable",
            "build",
            _msg(f"Maven compile failed: {_tail(step)}"),
            project or None,
        ))
    return out


_JAVA_OFFLINE_ARTIFACT = re.compile(
    r"Cannot access .+ in offline mode|has not been downloaded from it before",
    re.IGNORECASE,
)


def parse_java_test(step: StepResult, project: str) -> list[Finding]:
    if step.ok:
        return []
    if step.timed_out:
        return [Finding(
            "java-test", "timeout", "medium", "probable", "test",
            "Java test suite exceeded the sandbox time limit", project or None,
        )]
    text = step.stdout + "\n" + step.stderr
    if _JAVA_OFFLINE_ARTIFACT.search(text):
        return [Finding(
            "java-test", "offline-artifact-missing", "low", "info", "environment",
            _msg(f"Maven test provider or artifact missing offline: {_tail(step)}"),
            project or None,
        )]
    out: list[Finding] = []
    for m in _JAVA_TEST_FAIL.finditer(text):
        out.append(Finding(
            "java-test",
            "test-failure",
            "high",
            "probable",
            "test",
            _msg(f"failing test {m.group('cls')}.{m.group('method')}"),
            project or None,
        ))
        if len(out) >= 50:
            return out
    if not out:
        summary = _JAVA_SUREFIRE_SUMMARY.search(text)
        msg = (
            f"Java tests failed (failures={summary.group('fail')}, "
            f"errors={summary.group('err')})"
            if summary
            else f"Java test run failed: {_tail(step)}"
        )
        out.append(Finding("java-test", "test-failure", "high", "probable", "test",
                           _msg(msg), project or None))
    return out


def parse_java_static(step: StepResult, project: str) -> list[Finding]:
    if step.ok:
        return []
    return [Finding(
        "java-static",
        "static-check-failed",
        "medium",
        "probable",
        "security",
        _msg(f"Java static analysis reported violations: {_tail(step)}"),
        project or None,
    )]


def _deps_parser(kind: str) -> Parser:
    def parse(step: StepResult, project: str) -> list[Finding]:
        text = step.stdout + step.stderr
        if step.ok and "NEXUS_DEPS_FAILED" not in text:
            return []
        tail = _tail(step)
        if step.timed_out or _NETWORK.search(text):
            # the registry was slow or unreachable: an environment problem, not a code defect
            return [Finding(f"{kind}-install", "dependency-install-network", "low", "info",
                            "environment", "dependency download timed out or the package "
                            "registry was unreachable", project or None,
                            evidence=_msg(tail[-280:]))]
        return [Finding(f"{kind}-install", "dependency-install-failed", "medium", "probable",
                        "environment", "dependency installation failed", project or None,
                        evidence=_msg(tail[-280:]))]
    return parse
