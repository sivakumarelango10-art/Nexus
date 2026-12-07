"""Deterministic starter templates. Each one passes NEXUS's own scan (lint clean, tests green).

The AI never writes the scaffold directly: it only supplies text (title, problem, features,
roadmap) that is inserted into Markdown, so a model cannot smuggle code into a new repository.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TEMPLATES = ("python-cli", "fastapi-service", "node-typescript")

GITIGNORE_PY = "__pycache__/\n*.pyc\n.venv/\n.env\n.env.*\n!.env.example\n.pytest_cache/\n"
GITIGNORE_NODE = "node_modules/\ndist/\n.env\n.env.*\n!.env.example\ncoverage/\n"


@dataclass(frozen=True)
class IdeaText:
    name: str
    title: str
    problem: str
    audience: str
    features: tuple[str, ...]
    roadmap: tuple[str, ...]


def _md(text: str, limit: int = 400) -> str:
    """Plain, single-line Markdown text: no HTML, links, images or code fences from the model."""
    text = re.sub(r"[<>`\[\]!]", "", text).replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _module(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", name.lower().replace("-", "_")).strip("_") or "app"


def readme(idea: IdeaText, run: str, test: str) -> str:
    features = "\n".join(f"- {_md(f, 160)}" for f in idea.features[:8]) or "- (to be defined)"
    return (
        f"# {_md(idea.title, 100)}\n\n{_md(idea.problem)}\n\n"
        f"**Audience:** {_md(idea.audience, 200)}\n\n## Planned features\n\n{features}\n\n"
        f"## Develop\n\n```bash\n{run}\n{test}\n```\n\n"
        "See [ROADMAP.md](ROADMAP.md). Created by NEXUS AI as a private starter project.\n"
    )


def roadmap(idea: IdeaText) -> str:
    items = "\n".join(f"- [ ] {_md(r, 200)}" for r in idea.roadmap[:12]) or "- [ ] MVP"
    return f"# Roadmap\n\n{items}\n"


def render(template: str, idea: IdeaText) -> dict[str, str]:
    if template not in TEMPLATES:
        raise ValueError(f"unknown template {template!r}")
    mod = _module(idea.name)
    if template == "node-typescript":
        files = {
            ".gitignore": GITIGNORE_NODE,
            "package.json": (
                '{\n  "name": "' + idea.name + '",\n  "version": "0.1.0",\n  "private": true,\n'
                '  "type": "module",\n  "scripts": {\n    "build": "tsc -p tsconfig.json",\n'
                '    "test": "npm run build && node --test"\n  },\n'
                '  "devDependencies": {\n    "typescript": "^5.6.0"\n  }\n}\n'),
            "tsconfig.json": (
                '{\n  "compilerOptions": {\n    "target": "ES2022",\n    "module": "NodeNext",\n'
                '    "moduleResolution": "NodeNext",\n    "strict": true,\n'
                '    "outDir": "dist",\n    "rootDir": "src",\n    "skipLibCheck": true\n  },\n'
                '  "include": ["src"]\n}\n'),
            "src/index.ts": (
                "export function greet(name: string): string {\n"
                "  return `Hello, ${name}!`;\n}\n"),
            "test/index.test.mjs": (
                "import { test } from 'node:test';\nimport assert from 'node:assert/strict';\n"
                "import { greet } from '../dist/index.js';\n\n"
                "test('greet', () => {\n  assert.equal(greet('NEXUS'), 'Hello, NEXUS!');\n});\n"),
        }
        run, test = "npm install && npm run build", "npm test"
    elif template == "fastapi-service":
        files = {
            ".gitignore": GITIGNORE_PY,
            "requirements.txt": "fastapi>=0.115\nuvicorn>=0.30\nhttpx>=0.27\npytest>=8\n",
            "pytest.ini": "[pytest]\npythonpath = .\ntestpaths = tests\n",
            f"{mod}/__init__.py": "",
            f"{mod}/main.py": (
                "from fastapi import FastAPI\n\napp = FastAPI(title=" + repr(idea.title[:80]) +
                ")\n\n\n@app.get(\"/health\")\ndef health() -> dict[str, str]:\n"
                "    return {\"status\": \"ok\"}\n"),
            "tests/__init__.py": "",
            "tests/test_health.py": (
                "from fastapi.testclient import TestClient\n\n"
                f"from {mod}.main import app\n\n\n"
                "def test_health() -> None:\n"
                "    assert TestClient(app).get(\"/health\").json() == {\"status\": \"ok\"}\n"),
        }
        run, test = f"pip install -r requirements.txt && uvicorn {mod}.main:app --reload", "pytest"
    else:
        files = {
            ".gitignore": GITIGNORE_PY,
            "requirements.txt": "pytest>=8\n",
            "pytest.ini": "[pytest]\npythonpath = .\ntestpaths = tests\n",
            f"{mod}/__init__.py": "",
            f"{mod}/__main__.py": (
                "import argparse\n\n\ndef main(argv: list[str] | None = None) -> int:\n"
                "    parser = argparse.ArgumentParser(prog=" + repr(idea.name) + ")\n"
                "    parser.add_argument(\"--version\", action=\"store_true\")\n"
                "    args = parser.parse_args(argv)\n"
                "    print(\"0.1.0\" if args.version else \"ok\")\n    return 0\n\n\n"
                "if __name__ == \"__main__\":\n    raise SystemExit(main())\n"),
            "tests/__init__.py": "",
            "tests/test_cli.py": (
                f"from {mod}.__main__ import main\n\n\n"
                "def test_main() -> None:\n    assert main([]) == 0\n"),
        }
        run, test = f"python -m {mod}", "pytest"
    files["README.md"] = readme(idea, run, test)
    files["ROADMAP.md"] = roadmap(idea)
    return files
