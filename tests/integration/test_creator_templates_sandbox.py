"""Workflow K: every starter template NEXUS can commit installs, builds and passes its own tests.

Runs in the real Docker sandbox (installs with network, tests and builds without), exactly as a
scan would treat the generated repository. Opt-in: `uv run pytest -m docker`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from nexus.creator.templates import TEMPLATES, IdeaText, render
from nexus.execution.sandbox import NODE_IMAGE, PYTHON_IMAGE, DockerSandbox, StepResult

pytestmark = pytest.mark.docker

IDEA = IdeaText(name="habit-forge", title="Habit Forge", problem="Tracking habits is tedious.",
                audience="solo developers", features=("streaks", "reminders"),
                roadmap=("MVP", "sync"))
VENV = "/work/.nexus/venv"
PIP = f"{VENV}/bin/pip install -q --disable-pip-version-check"

# template -> (image, install step with network, verification step without network)
PLANS = {
    "python-cli": (PYTHON_IMAGE, f"python -I -m venv {VENV} && {PIP} -r requirements.txt",
                   f"{VENV}/bin/python -m pytest -q -p no:cacheprovider && "
                   f"{VENV}/bin/python -m habit_forge"),
    "fastapi-service": (PYTHON_IMAGE, f"python -I -m venv {VENV} && {PIP} -r requirements.txt",
                        f"{VENV}/bin/python -m pytest -q -p no:cacheprovider"),
    "node-typescript": (NODE_IMAGE, "npm install --ignore-scripts --no-audit --no-fund "
                                    "--loglevel=error",
                        "npm test 2>&1"),
}


@pytest.fixture(scope="module")
def box() -> DockerSandbox:
    sandbox = DockerSandbox()
    if not sandbox.available():
        pytest.skip("Docker is not running")
    return sandbox


def _report(step: StepResult) -> str:
    return f"{step.name} exit {step.exit_code}\n{step.stdout[-2000:]}\n{step.stderr[-2000:]}"


def test_every_template_has_a_plan() -> None:
    assert set(PLANS) == set(TEMPLATES)


@pytest.mark.parametrize("template", TEMPLATES)
def test_generated_project_installs_builds_and_passes_its_tests(
        template: str, box: DockerSandbox, tmp_path: Path) -> None:
    for path, text in render(template, IDEA).items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    image, install, verify = PLANS[template]
    with box.session(tmp_path, image) as session:
        installed = session.step(f"install:{template}", image, install, network=True)
        assert installed.ok, _report(installed)
        checked = session.step(f"verify:{template}", image, verify, network=False)
        assert checked.ok, _report(checked)
    assert "passed" in checked.stdout or "# pass 1" in checked.stdout, _report(checked)
