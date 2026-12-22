"""docs/API_REFERENCE.md is generated: the committed file must be what the generator writes."""

from __future__ import annotations

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_committed_api_reference_matches_the_generator() -> None:
    script = runpy.run_path(str(ROOT / "scripts" / "gen_api_reference.py"))
    committed = (ROOT / "docs" / "API_REFERENCE.md").read_text(encoding="utf-8")
    assert script["generate"]() == committed, (
        "run `uv run python scripts/gen_api_reference.py`; to change an endpoint's text, edit its "
        "docstring in the code (or NOTES in the script when it has none)")
