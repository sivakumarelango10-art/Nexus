"""The readable text of a web page, and the passages that matter for a question."""

from __future__ import annotations

import re
from html.parser import HTMLParser

_SKIP = {"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside",
         "form", "iframe", "object", "button", "select", "textarea", "dialog"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
         "track", "wbr"}
_MAY_STAY_OPEN = {"p", "li", "dt", "dd", "td", "th", "tr", "option"}
_BLOCK = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "section",
          "article", "table", "ul", "ol", "dl", "dt", "dd", "blockquote", "main", "hr"}
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])"
                     r"|opacity\s*:\s*0(?![.\d])", re.I)
_WORD = re.compile(r"[a-z0-9][a-z0-9.+#_-]{1,}", re.I)
_COMMON_TEXT = ("the a an and or of to in on for with is are was be do does did how what why "
                "when which who can could should would i you it this that from by as at my me "
                "we our your about into use using not no search web online please")
_COMMON = frozenset(_COMMON_TEXT.split())


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.parts: list[str] = []
        self._in_title = False
        self._skip: str | None = None
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip:
            self._depth += tag == self._skip
            return
        found = dict(attrs)
        # text a visitor cannot see is a common place for instructions aimed at a model
        hidden = "hidden" in found or found.get("aria-hidden") == "true" or bool(
            _HIDDEN.search(found.get("style") or ""))
        if tag not in _VOID and (tag in _SKIP or (hidden and tag not in _MAY_STAY_OPEN)):
            self._skip, self._depth = tag, 1
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            self._depth -= tag == self._skip
            if self._depth <= 0:
                self._skip = None
        elif tag == "title":
            self._in_title = False
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.parts.append(data)


def page_text(html: str) -> tuple[str, str]:
    """→ (title, text), one paragraph per line."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return " ".join(parser.title.split())[:200], "\n".join(line for line in lines if line)


def terms(text: str) -> set[str]:
    return {w.lower().strip(".-_") for w in _WORD.findall(text)} - _COMMON


def passages(text: str, question: str, limit: int) -> str:
    """The parts of a long text that share the most words with the question, in their order."""
    if len(text) <= limit:
        return text
    wanted = terms(question)
    blocks: list[str] = []
    for line in text.splitlines():
        for start in range(0, len(line), 600):
            piece = line[start:start + 600]
            if blocks and len(blocks[-1]) + len(piece) < 400:
                blocks[-1] += "\n" + piece
            else:
                blocks.append(piece)
    scored = sorted(range(len(blocks)), key=lambda i: (-len(wanted & terms(blocks[i])), i))
    chosen: list[int] = []
    size = 0
    for i in scored:
        if size + len(blocks[i]) + 3 > limit:
            continue
        chosen.append(i)
        size += len(blocks[i]) + 3
    return "\n…\n".join(blocks[i] for i in sorted(chosen))[:limit]
