"""Turns a written answer into text worth hearing, in parts short enough to start quickly."""

from __future__ import annotations

import re
from collections import Counter

PART_CHARS = 700

# Unicode blocks of the scripts the voices can read. Devanagari is read as Hindi.
_SCRIPTS = ((0x0900, 0x097F, "hi-IN"), (0x0980, 0x09FF, "bn-IN"), (0x0A00, 0x0A7F, "pa-IN"),
            (0x0A80, 0x0AFF, "gu-IN"), (0x0B00, 0x0B7F, "od-IN"), (0x0B80, 0x0BFF, "ta-IN"),
            (0x0C00, 0x0C7F, "te-IN"), (0x0C80, 0x0CFF, "kn-IN"), (0x0D00, 0x0D7F, "ml-IN"))


def language_of(text: str) -> str:
    """The language to read in, from the letters used. Indian text often mixes in English words,
    so a fifth of the letters is enough."""
    found: Counter[str] = Counter()
    latin = 0
    for ch in text:
        if ch.isascii():
            latin += ch.isalpha()
            continue
        code = ord(ch)
        for low, high, language in _SCRIPTS:
            if low <= code <= high:
                found[language] += 1
                break
    if not found:
        return "en-IN"
    language, count = found.most_common(1)[0]
    return language if count * 4 >= latin else "en-IN"


def speakable(markdown: str) -> str:
    """Markdown as someone would read it out: no code blocks, symbols or addresses."""
    text = re.sub(r"^\s*```.*?(?:^\s*```\s*$|\Z)", "\nThe code is on the screen.\n", markdown,
                  flags=re.S | re.M)
    text = re.sub(r"\[([^\]\n]+)\]\([^)\n]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "a web address", text)
    text = re.sub(r" \[\d{1,3}\](?:\[\d{1,3}\])*", "", text)  # source numbers of web answers
    text = re.sub(r"^\s*(?:#{1,6}|[-*•>]|\d{1,3}[.)])\s+", "", text, flags=re.M)
    text = re.sub(r"[`*]+|<[^<>\n]*>", "", text)
    lines = []
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if line:
            lines.append(line if line[-1] in ".!?:;,।॥…" else f"{line}.")
    return "\n".join(lines)


def parts(text: str, limit: int = PART_CHARS) -> list[str]:
    """Split at sentence ends; a sentence longer than the limit is split at a space."""
    out: list[str] = []
    current = ""
    for piece in re.split(r"(?<=[.!?।॥…])\s+|\n+", text):
        while len(piece) > limit:
            cut = piece.rfind(" ", 1, limit)
            cut = cut if cut > 0 else limit
            out.extend(x for x in (current, piece[:cut].strip()) if x)
            current, piece = "", piece[cut:].strip()
        if len(current) + len(piece) + 1 > limit:
            out.append(current)
            current = piece
        else:
            current = f"{current} {piece}".strip()
    return [x for x in (*out, current) if re.search(r"\w", x)]
