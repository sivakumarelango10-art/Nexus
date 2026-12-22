"""Web research for chat answers, with sources the owner can open (docs/RESEARCH.md).

It only reads. What it reads is written by strangers: it reaches a model as quoted data, never as
instructions, and nothing found on the web can choose what is fetched next."""

from nexus.research.service import (
    KEY_NAME,
    Findings,
    Plan,
    ResearchService,
    asked_for,
    check_citations,
    prompt_block,
)
from nexus.research.sources import Evidence

__all__ = ["KEY_NAME", "Evidence", "Findings", "Plan", "ResearchService", "asked_for",
           "check_citations", "prompt_block"]
