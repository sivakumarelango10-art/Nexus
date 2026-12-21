"""Search/replace edits proposed by a model, applied defensively to a job working copy.

Model output is untrusted data: every path is resolved inside the job root, symlinks and
binary files are refused, and each `search` must match exactly once.
"""

from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nexus.core.policy import FileChange

MAX_EDITS = 8
MAX_FILE_BYTES = 400_000


class EditError(ValueError):
    pass


@dataclass(frozen=True)
class Edit:
    path: str
    search: str
    replace: str

    @classmethod
    def parse_many(cls, raw: Any) -> list[Edit]:
        if not isinstance(raw, list) or not raw:
            raise EditError("`edits` must be a non-empty list")
        if len(raw) > MAX_EDITS:
            raise EditError(f"too many edits ({len(raw)} > {MAX_EDITS})")
        out: list[Edit] = []
        for item in raw:
            if not isinstance(item, dict):
                raise EditError("each edit must be an object")
            path, search, replace = item.get("path"), item.get("search"), item.get("replace")
            if not (isinstance(path, str) and isinstance(search, str)
                    and isinstance(replace, str)):
                raise EditError("edit needs string path/search/replace")
            if search == replace:
                raise EditError(f"no-op edit for {path}")
            path = path.strip()
            out.append(cls(path[2:] if path.startswith("./") else path, search, replace))
        return out


@dataclass
class PatchResult:
    changes: list[FileChange]
    contents: dict[str, str]
    diff: str
    originals: dict[str, str] = field(default_factory=dict)

    @property
    def diff_hash(self) -> str:
        return digest(self.diff)


def _resolve(root: Path, rel: str) -> Path:
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    if not rel or rel.startswith("/") or ".." in parts or parts[0] == ".git":
        raise EditError(f"refused path {rel!r}")
    target = (root / rel)
    resolved = target.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise EditError(f"path escapes the working copy: {rel!r}")
    if target.is_symlink():
        raise EditError(f"refusing to edit a symlink: {rel!r}")
    return target


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n")


def normalise(text: str) -> str:
    """Line endings as the edits see them (CRLF -> LF)."""
    return _normalise(text)


def file_diff(rel: str, old: str, new: str) -> list[str]:
    return list(difflib.unified_diff(old.splitlines(keepends=True),
                                     new.splitlines(keepends=True), f"a/{rel}", f"b/{rel}", n=3))


def render_diff(originals: dict[str, str], contents: dict[str, str]) -> str:
    """The reviewed diff of `contents` against `originals`, in the order of `contents`: exactly
    what `apply_edits` stores, so a stored patch can be checked against its approved diff."""
    return "\n".join("".join(file_diff(rel, originals.get(rel, ""), new))
                     for rel, new in contents.items())


def digest(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8")).hexdigest()


def _match_lines(text: str, search: str) -> list[int]:
    """Return 1-indexed line numbers where `search` begins in `text` (up to 10 hits)."""
    hits: list[int] = []
    start = 0
    while len(hits) < 10:
        idx = text.find(search, start)
        if idx < 0:
            break
        hits.append(text.count("\n", 0, idx) + 1)
        start = idx + max(1, len(search))
    return hits


def _nearest_line_hint(text: str, search: str) -> str:
    """Read-only diagnostic hint showing the closest existing line when an anchor fails.

    Never used to apply an edit.
    """
    needle = next((ln.strip() for ln in search.splitlines() if ln.strip()), "")
    if not needle:
        return ""
    best_ratio = 0.0
    best_line = 0
    best_text = ""
    for lineno, raw in enumerate(text.splitlines(), 1):
        cand = raw.strip()
        if not cand:
            continue
        ratio = difflib.SequenceMatcher(None, needle, cand).ratio()
        if ratio > best_ratio:
            best_ratio, best_line, best_text = ratio, lineno, raw
    if best_ratio < 0.35 or not best_line:
        return ""
    return f"; nearest line {best_line}: {best_text[:160]!r}"


def apply_edits(root: Path, edits: list[Edit]) -> PatchResult:
    originals: dict[str, str] = {}
    current: dict[str, str] = {}
    for edit in edits:
        target = _resolve(root, edit.path)
        rel = edit.path.replace("\\", "/")
        if rel not in current:
            if target.exists():
                if target.stat().st_size > MAX_FILE_BYTES:
                    raise EditError(f"{rel} is too large to edit")
                raw = target.read_bytes()
                if b"\0" in raw[:8000]:
                    raise EditError(f"{rel} is binary")
                text = _normalise(raw.decode("utf-8", errors="strict"))
            elif edit.search == "":
                text = ""
            else:
                raise EditError(f"{rel} does not exist")
            originals[rel] = current[rel] = text
        text = current[rel]
        search = _normalise(edit.search)
        if search == "":
            if text:
                raise EditError(f"empty search only allowed when creating {rel}")
            current[rel] = _normalise(edit.replace)
            continue
        count = text.count(search)
        if count == 0:
            # tolerate trailing-whitespace drift from the model, never fuzzier than that
            stripped = "\n".join(line.rstrip() for line in search.split("\n"))
            text_stripped = "\n".join(line.rstrip() for line in text.split("\n"))
            if text_stripped.count(stripped) == 1 and text_stripped != text:
                text, search, count = text_stripped, stripped, 1
        if count != 1:
            if count == 0:
                hint = _nearest_line_hint(text, search)
                raise EditError(
                    f"search text must match exactly once in {rel} (matched 0){hint}"
                )
            lines = ", ".join(str(n) for n in _match_lines(text, search))
            raise EditError(
                f"search text must match exactly once in {rel} (matched {count} at lines {lines})"
            )
        current[rel] = text.replace(search, _normalise(edit.replace), 1)

    changes: list[FileChange] = []
    contents: dict[str, str] = {}
    for rel, new in current.items():
        old = originals[rel]
        if new == old:
            continue
        lines = file_diff(rel, old, new)
        added = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
        removed = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
        changes.append(FileChange(rel, added, removed, created=old == ""))
        contents[rel] = new
        target = _resolve(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new, encoding="utf-8", newline="\n")
    if not changes:
        raise EditError("edits produced no change")
    changed_originals = {c.path: originals[c.path] for c in changes if c.path in originals}
    return PatchResult(changes, contents, render_diff(originals, contents), changed_originals)
