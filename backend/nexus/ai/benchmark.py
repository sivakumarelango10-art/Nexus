"""Small fixed benchmark to decide which models get which tasks (AI_PROVIDER_STRATEGY §4)."""

from __future__ import annotations

import ast
import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from nexus.ai.models import AIRequest, RoutingFailure
from nexus.ai.providers.base import Provider
from nexus.ai.structured import StructuredOutputError, extract_json
from nexus.redaction import redact

_FENCE = re.compile(r"```(?:python|py)?[ \t]*\r?\n(.*?)```", re.S)
_THINK = re.compile(r"<think>.*?</think>", re.S)


def _code(out: str) -> str:
    out = _THINK.sub("", out)
    m = _FENCE.search(out)
    return (m.group(1) if m else out).strip()


def patch_is_correct(out: str) -> bool:
    """Structural check of the fixed `average` - parsed with ast, never executed."""
    try:
        tree = ast.parse(_code(out))
    except SyntaxError:
        return False
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "average"), None)
    if fn is None:
        return False
    returns = [n.value for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value]
    if not returns:
        return False

    def adds_one(node: ast.AST) -> bool:
        return any(isinstance(b, ast.BinOp) and isinstance(b.op, ast.Add)
                   and any(isinstance(x, ast.Constant) and x.value == 1
                           for x in (b.left, b.right)) for b in ast.walk(node))

    def is_mean(node: ast.AST) -> bool:
        for b in ast.walk(node):
            if isinstance(b, ast.BinOp) and isinstance(b.op, ast.Div):
                right = b.right
                if isinstance(right, ast.Call) and getattr(right.func, "id", "") == "len":
                    return True
            name = getattr(b.func, "attr", getattr(b.func, "id", "")) \
                if isinstance(b, ast.Call) else ""
            if name in ("mean", "fmean"):
                return True
        return False

    return not any(adds_one(r) for r in returns) and any(is_mean(r) for r in returns)

BUGGY = '''def average(values):
    total = 0
    for v in values:
        total += v
    return total / len(values) + 1
'''

TASKS = [
    ("json_compliance",
     'Return a JSON object {"language": <string>, "lines": <int>} for this code:\n' + BUGGY,
     lambda out: isinstance(extract_json(out), dict)
     and {"language", "lines"} <= set(extract_json(out))),
    ("bug_detection",
     "One sentence: what is the bug in this function?\n" + BUGGY,
     lambda out: "+ 1" in out or "+1" in out or "plus one" in out.lower()
     or "adds 1" in out.lower() or "adds one" in out.lower()),
    ("patch",
     "Fix the bug. Reply with ONLY the corrected Python function, no prose.\n" + BUGGY,
     patch_is_correct),
]


@dataclass
class BenchResult:
    provider: str
    model: str
    task: str
    passed: bool
    latency_ms: int
    error: str | None = None
    output: str = ""  # redacted excerpt, for diagnosing failures


async def run_benchmark(provider: Provider, model: str) -> list[BenchResult]:
    results: list[BenchResult] = []
    for name, prompt, check in TASKS:
        start = time.monotonic()
        try:
            resp = await provider.generate(
                AIRequest(f"bench:{name}", prompt, complexity="low",
                          json_mode=name == "json_compliance", max_output_tokens=400,
                          timeout_s=300), model)
            try:
                passed = bool(check(resp.text))
            except StructuredOutputError:
                passed = False
            results.append(BenchResult(provider.name, model, name, passed, resp.latency_ms,
                                       output=redact(resp.text)[:600]))
        except (RoutingFailure, Exception) as exc:  # noqa: BLE001 - benchmark must report all
            results.append(BenchResult(provider.name, model, name, False,
                                       int((time.monotonic() - start) * 1000), str(exc)[:200]))
    return results


def save_report(results: list[BenchResult], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(r) for r in results], indent=2), encoding="utf-8")
