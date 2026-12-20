"""Structural AST and pytest collection validation for Python test patches."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from nexus.repair.edits import PatchResult

_PYTEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|spec)/[^/]+\.py$|(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$",
    re.I,
)
_NODE_ID_LINE_RE = re.compile(r"^[A-Za-z0-9_./\\-]+\.py::\S+$")
_COLLECT_ERROR_RE = re.compile(
    r"(?:^ERROR collecting\b|^INTERNALERROR>|^\d+\s+errors?\s+in\b)",
    re.M,
)
_ASSERT_CALL_NAMES = frozenset({"raises", "warns", "deprecated_call", "fail", "assert_raises"})


def is_python_test_path(path: str) -> bool:
    """Return True when ``path`` looks like a Python pytest test module."""
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm.lower().endswith(".py"):
        return False
    name = norm.rsplit("/", 1)[-1].lower()
    if name == "__init__.py":
        return False
    return bool(_PYTEST_PATH_RE.search(norm))


@dataclass(frozen=True)
class DiscoverableTest:
    """One statically discoverable Python test function or TestCase/Test* method."""

    qualname: str
    case_count: int
    body_dump: str
    calls: tuple[ast.Call, ...]
    asserts: tuple[ast.Assert, ...]
    has_check_call: bool


@dataclass
class PythonTestAstReport:
    """Result of lexical-scope AST analysis for a Python test file."""

    path: str
    parse_error: str | None = None
    discoverable: dict[str, DiscoverableTest] = field(default_factory=dict)
    nested_tests: list[tuple[str, str]] = field(default_factory=list)
    non_discoverable_classes: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def total_case_count(self) -> int:
        return sum(t.case_count for t in self.discoverable.values())


def _is_constant_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
        return _is_constant_expr(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_expr(el) for el in node.elts)
    return False


def _is_pure_ast(node: ast.AST) -> bool:
    """Return True when evaluating ``node`` performs no calls, awaits, yields, or walrus ops."""
    return not any(
        isinstance(
            sub,
            (ast.Call, ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr, ast.Lambda),
        )
        for sub in ast.walk(node)
    )


def find_unittest_dummy(call: ast.Call) -> str | None:
    """Detect constant or reflexive ``unittest`` assertions."""
    if not isinstance(call.func, ast.Attribute):
        return None
    method = call.func.attr
    if method in ("assertTrue", "assertFalse") and call.args and _is_constant_expr(call.args[0]):
        return "dummy constant unittest assertion"
    if (
        method in ("assertEqual", "assertNotEqual", "assertIs", "assertIsNot")
        and len(call.args) >= 2
    ):
        a, b = call.args[0], call.args[1]
        if _is_constant_expr(a) and _is_constant_expr(b):
            return "tautological constant unittest comparison"
        if (
            _is_pure_ast(a)
            and _is_pure_ast(b)
            and ast.dump(a, include_attributes=False) == ast.dump(b, include_attributes=False)
        ):
            return "tautological self-comparison unittest assertion"
    return None


def _is_assertion_call(call: ast.Call) -> bool:
    fn = call.func
    if isinstance(fn, ast.Attribute):
        name = fn.attr
    elif isinstance(fn, ast.Name):
        name = fn.id
    else:
        return False
    return name.startswith("assert") or name in _ASSERT_CALL_NAMES


def _parametrize_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    total = 1
    for dec in fn.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        target = dec.func
        is_param = (
            (isinstance(target, ast.Attribute) and target.attr == "parametrize")
            or (isinstance(target, ast.Name) and target.id == "parametrize")
        )
        if not is_param:
            continue
        argvals: ast.AST | None = dec.args[1] if len(dec.args) >= 2 else None
        if argvals is None:
            for kw in dec.keywords:
                if kw.arg == "argvalues":
                    argvals = kw.value
                    break
        if isinstance(argvals, (ast.List, ast.Tuple, ast.Set)) and argvals.elts:
            total *= len(argvals.elts)
    return total


def _is_unittest_subclass(cls: ast.ClassDef) -> bool:
    for base in cls.bases:
        if isinstance(base, ast.Name) and base.id.endswith("TestCase"):
            return True
        if isinstance(base, ast.Attribute) and base.attr.endswith("TestCase"):
            return True
    return False


def _collect_nested_test_defs(
    node: ast.AST, enclosing_name: str, out: list[tuple[str, str]]
) -> None:
    """Find any ``def test_*`` or ``async def test_*`` nested inside a function/non-test scope."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if child.name.startswith("test_"):
                out.append((enclosing_name, child.name))
            _collect_nested_test_defs(child, f"{enclosing_name}.{child.name}", out)
        elif isinstance(child, ast.ClassDef):
            _collect_nested_test_defs(child, f"{enclosing_name}.{child.name}", out)
        else:
            _collect_nested_test_defs(child, enclosing_name, out)


def _record_discoverable_test(
    report: PythonTestAstReport,
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    qualname: str,
) -> None:
    calls = tuple(n for n in ast.walk(fn) if isinstance(n, ast.Call))
    asserts = tuple(n for n in ast.walk(fn) if isinstance(n, ast.Assert))
    has_check_call = any(_is_assertion_call(c) for c in calls)
    report.discoverable[qualname] = DiscoverableTest(
        qualname=qualname,
        case_count=_parametrize_count(fn),
        body_dump=ast.dump(fn, include_attributes=False),
        calls=calls,
        asserts=asserts,
        has_check_call=has_check_call,
    )
    _collect_nested_test_defs(fn, qualname, report.nested_tests)


def _visit_class(
    report: PythonTestAstReport,
    cls: ast.ClassDef,
    *,
    class_prefix: str = "",
) -> None:
    full_cls = f"{class_prefix}.{cls.name}" if class_prefix else cls.name
    is_pytest_cls = cls.name.startswith("Test")
    is_ut_cls = _is_unittest_subclass(cls)
    has_init = any(
        isinstance(st, ast.FunctionDef) and st.name in ("__init__", "__new__")
        for st in cls.body
    )
    discoverable_cls = (is_pytest_cls and not has_init) or is_ut_cls

    for stmt in cls.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name.startswith("test_"):
                if discoverable_cls:
                    _record_discoverable_test(report, stmt, f"{full_cls}::{stmt.name}")
                else:
                    why = (
                        f"class '{full_cls}' defines __init__/__new__ and pytest cannot collect it"
                        if has_init
                        else f"class '{full_cls}' does not start with 'Test'"
                    )
                    report.non_discoverable_classes.append((full_cls, stmt.name, why))
                    _collect_nested_test_defs(
                        stmt, f"{full_cls}.{stmt.name}", report.nested_tests
                    )
            else:
                _collect_nested_test_defs(
                    stmt, f"{full_cls}.{stmt.name}", report.nested_tests
                )
        elif isinstance(stmt, ast.ClassDef):
            _visit_class(report, stmt, class_prefix=full_cls)
        else:
            _collect_nested_test_defs(stmt, full_cls, report.nested_tests)


def _visit_module_stmts(report: PythonTestAstReport, stmts: list[ast.stmt]) -> None:
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name.startswith("test_"):
                _record_discoverable_test(report, stmt, stmt.name)
            else:
                _collect_nested_test_defs(stmt, stmt.name, report.nested_tests)
        elif isinstance(stmt, ast.ClassDef):
            _visit_class(report, stmt)
        elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)):
            # Module-level control blocks can legally hold top-level tests (e.g., platform guards).
            child_blocks: list[list[ast.stmt]] = [stmt.body]
            if isinstance(stmt, (ast.If, ast.Try, ast.For, ast.AsyncFor)) and stmt.orelse:
                child_blocks.append(stmt.orelse)
            if isinstance(stmt, ast.Try):
                child_blocks.append(stmt.finalbody)
                for h in stmt.handlers:
                    child_blocks.append(h.body)
            for block in child_blocks:
                _visit_module_stmts(report, block)


def inspect_python_test_ast(path: str, source: str) -> PythonTestAstReport:
    """Analyze a Python test file with explicit lexical-scope rules matching pytest discovery."""
    report = PythonTestAstReport(path=path)
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        report.parse_error = exc.msg or "syntax error"
        return report
    _visit_module_stmts(report, tree.body)
    return report


def _check_test_body_quality(fp: str, test: DiscoverableTest, reasons: list[str]) -> None:
    """Reject added/modified tests that lack calls, lack assertions, or assert tautologies."""
    if not test.calls:
        reasons.append(f"test {fp}:{test.qualname} does not exercise any function/method call")

    bad_assert = False
    for call in test.calls:
        ut_why = find_unittest_dummy(call)
        if ut_why:
            reasons.append(f"{ut_why} in {fp}:{test.qualname}")
            bad_assert = True
            break

    if not bad_assert:
        for asrt in test.asserts:
            t = asrt.test
            if _is_constant_expr(t):
                reasons.append(f"dummy constant assertion in {fp}:{test.qualname}")
                bad_assert = True
                break
            if isinstance(t, ast.Compare):
                pairs = zip([t.left, *t.comparators[:-1]], t.comparators, strict=True)
                for lhs, rhs in pairs:
                    if _is_constant_expr(lhs) and _is_constant_expr(rhs):
                        reasons.append(
                            f"tautological constant comparison in {fp}:{test.qualname}"
                        )
                        bad_assert = True
                        break
                    if (
                        _is_pure_ast(lhs)
                        and _is_pure_ast(rhs)
                        and ast.dump(lhs, include_attributes=False)
                        == ast.dump(rhs, include_attributes=False)
                    ):
                        reasons.append(f"tautological self-comparison in {fp}:{test.qualname}")
                        bad_assert = True
                        break
                if bad_assert:
                    break

    if not test.asserts and not test.has_check_call:
        reasons.append(
            f"test {fp}:{test.qualname} has no assertion or pytest.raises check"
        )


def _diff_test_defs(diff: str, target_fp: str) -> tuple[list[str], set[str]]:
    """Fallback when ``PatchResult.originals`` was not supplied: extract removed/added defs."""
    removed: list[str] = []
    added: list[str] = []
    cur = ""
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            cur = line[6:]
            continue
        if line.startswith(("--- ", "@@ ")):
            continue
        if cur != target_fp:
            continue
        m = re.match(r"^[+-]\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(", line)
        if not m:
            continue
        if line.startswith("-"):
            removed.append(m.group(1))
        elif line.startswith("+"):
            added.append(m.group(1))
    added_set = set(added)
    return [name for name in dict.fromkeys(removed) if name not in added_set], added_set


def validate_python_test_patch(
    patch: PatchResult,
    *,
    require_new_tests: bool = False,
) -> tuple[bool, list[str]]:
    """Validate syntax, pytest discoverability, baseline preservation, and test quality."""
    reasons: list[str] = []
    new_discoverable_total = 0
    touched_py_tests = False

    for fp, content in patch.contents.items():
        if not fp.lower().endswith(".py") or content is None:
            continue
        new_report = inspect_python_test_ast(fp, content)
        if new_report.parse_error is not None:
            reasons.append(f"invalid Python syntax in {fp}: {new_report.parse_error}")
            continue
        if not is_python_test_path(fp):
            continue
        touched_py_tests = True

        for enclosing, nested in new_report.nested_tests:
            reasons.append(
                f"nested test function '{nested}' inside '{enclosing}' in {fp} is not "
                "discoverable by pytest; move it to module scope or a Test* class"
            )
        for cls_name, method_name, why in new_report.non_discoverable_classes:
            reasons.append(
                f"test method '{cls_name}.{method_name}' in {fp} is not discoverable ({why})"
            )

        has_original = fp in patch.originals
        old_source = patch.originals.get(fp, "")
        old_report = inspect_python_test_ast(fp, old_source) if has_original else None

        if old_report is not None and old_report.parse_error is None:
            missing = [q for q in old_report.discoverable if q not in new_report.discoverable]
            if missing:
                reasons.append(
                    f"modified Python test file {fp} removed or renamed existing "
                    f"discoverable test(s): {', '.join(missing)}"
                )
            if new_report.total_case_count < old_report.total_case_count:
                reasons.append(
                    f"modified Python test file {fp} reduced discoverable test count "
                    f"({old_report.total_case_count} -> {new_report.total_case_count})"
                )
            for qualname, new_test in new_report.discoverable.items():
                old_test = old_report.discoverable.get(qualname)
                if old_test is None:
                    new_discoverable_total += new_test.case_count
                    _check_test_body_quality(fp, new_test, reasons)
                else:
                    if new_test.case_count > old_test.case_count:
                        new_discoverable_total += new_test.case_count - old_test.case_count
                    if new_test.body_dump != old_test.body_dump:
                        _check_test_body_quality(fp, new_test, reasons)
        else:
            # Fallback when constructed manually from stored job.patch + diff without originals.
            removed_names, added_names = _diff_test_defs(patch.diff, fp)
            if removed_names:
                reasons.append(
                    f"modified Python test file {fp} removed or renamed existing "
                    f"test(s): {', '.join(removed_names)}"
                )
            for qualname, new_test in new_report.discoverable.items():
                short = qualname.rsplit("::", 1)[-1]
                if not added_names or short in added_names:
                    new_discoverable_total += new_test.case_count
                    _check_test_body_quality(fp, new_test, reasons)

    if require_new_tests and touched_py_tests and new_discoverable_total < 1:
        reasons.append(
            "tests improvement must add at least one new top-level or Test* class "
            "pytest-discoverable test case"
        )

    return len(reasons) == 0, list(dict.fromkeys(reasons))


def parse_pytest_collected_ids(
    stdout: str, project_prefix: str = ""
) -> tuple[list[str], str | None]:
    """Parse ``pytest --collect-only -q`` output into normalized node IDs or an error."""
    text = stdout or ""
    if _COLLECT_ERROR_RE.search(text):
        return [], "pytest collection encountered import or syntax errors"

    prefix = project_prefix.strip().strip("/")
    prefix = "" if prefix in ("", ".") else f"{prefix}/"
    ids: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _NODE_ID_LINE_RE.match(line):
            norm = line.replace("\\", "/")
            if prefix and not norm.startswith(prefix):
                norm = f"{prefix}{norm}"
            ids.append(norm)
    return list(dict.fromkeys(ids)), None


def compare_collected_test_ids(
    baseline_ids: Sequence[str] | None,
    candidate_ids: Sequence[str] | None,
    *,
    require_new_tests: bool = False,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Compare runtime pytest collected node IDs between baseline and patched code.

    Fails closed whenever either collection set is ``None`` (collection did not run).
    """
    reasons: list[str] = []
    if candidate_ids is None:
        reasons.append("pytest test collection did not run for the patched workspace")
    if baseline_ids is None:
        reasons.append("baseline pytest test collection could not be established")
    if reasons or baseline_ids is None or candidate_ids is None:
        return False, reasons, {
            "passed": False,
            "baseline_count": len(baseline_ids) if baseline_ids is not None else None,
            "candidate_count": len(candidate_ids) if candidate_ids is not None else None,
            "baseline_tests": list(baseline_ids) if baseline_ids is not None else None,
            "candidate_tests": list(candidate_ids) if candidate_ids is not None else None,
            "added": [],
            "missing": [],
            "reasons": reasons,
        }

    base_list = list(dict.fromkeys(baseline_ids))
    cand_list = list(dict.fromkeys(candidate_ids))
    base_set = set(base_list)
    cand_set = set(cand_list)

    missing = [tid for tid in base_list if tid not in cand_set]
    added = [tid for tid in cand_list if tid not in base_set]
    if missing:
        reasons.append(
            f"existing collected pytest test(s) missing or renamed: {', '.join(missing[:8])}"
        )
    if len(cand_list) < len(base_list):
        reasons.append(
            f"collected pytest test count decreased ({len(base_list)} -> {len(cand_list)})"
        )
    if require_new_tests and not added:
        reasons.append(
            "test contribution produced zero newly collected pytest node IDs"
        )

    meta: dict[str, Any] = {
        "passed": len(reasons) == 0,
        "baseline_count": len(base_list),
        "candidate_count": len(cand_list),
        "baseline_tests": base_list[:200],
        "candidate_tests": cand_list[:200],
        "added": added[:100],
        "missing": missing[:100],
        "reasons": reasons,
    }
    return len(reasons) == 0, reasons, meta
