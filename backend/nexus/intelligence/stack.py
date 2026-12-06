"""Read-only stack signals from a repository's file tree and dependency manifests.

Repository content is untrusted: manifests are size-capped, parsed with safe parsers
(json / tomllib / regex) and never executed. Output is a sorted list of plain strings:
``manifest:<name>``, ``dep:<package>``, ``file:<kind>``, ``dir:<kind>``.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable
from pathlib import PurePosixPath

MANIFEST_NAMES = (
    "package.json",
    "requirements.txt",
    "pyproject.toml",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "pubspec.yaml",
    "go.mod",
    "Cargo.toml",
    "composer.json",
)
MAX_MANIFESTS = 4
MAX_MANIFEST_BYTES = 200_000
MAX_DEPTH = 2  # root, one and two folders down (e.g. frontend/, apps/web/)

_SKIP_DIRS = {
    "node_modules", "vendor", "dist", "build", ".next", "out", "venv", ".venv", "env",
    "site-packages", "__pycache__", ".git", "coverage", "examples", "example", "docs",
    "test", "tests", "fixtures",
}

_FILE_MARKERS = {
    ".blend": "file:blend",
    ".glb": "file:glb",
    ".gltf": "file:glb",
    ".fbx": "file:3d_model",
    ".obj": "file:3d_model",
    ".ipynb": "file:notebook",
    ".glsl": "file:shader",
    ".frag": "file:shader",
    ".vert": "file:shader",
    ".apk": "file:apk",
}
_DIR_MARKERS = {"android": "dir:android", "ios": "dir:ios"}

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)")
_PEP508_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)")
# Markers found in JVM / Go / Rust / PHP manifests by substring.
_TEXT_MARKERS = {
    "spring-boot": "dep:spring-boot",
    "com.android.application": "dep:android",
    "com.android.library": "dep:android",
    "langchain4j": "dep:langchain",
    "deeplearning4j": "dep:deeplearning4j",
    "github.com/gin-gonic/gin": "dep:gin",
    "github.com/gofiber/fiber": "dep:fiber",
    "actix-web": "dep:actix-web",
    "axum": "dep:axum",
    "bevy": "dep:bevy",
    "laravel/framework": "dep:laravel",
    "symfony/": "dep:symfony",
    "flutter:": "dep:flutter",
    "openai": "dep:openai",
    "ollama": "dep:ollama",
}


def _is_skipped(path: PurePosixPath) -> bool:
    return any(part in _SKIP_DIRS or part.startswith(".") for part in path.parts[:-1])


def select_manifests(paths: Iterable[str]) -> list[str]:
    """Pick up to MAX_MANIFESTS manifest paths, shallowest first, skipping vendored dirs."""
    found: list[tuple[int, int, str]] = []
    for raw in paths:
        path = PurePosixPath(raw)
        depth = len(path.parts) - 1
        if path.name not in MANIFEST_NAMES or depth > MAX_DEPTH or _is_skipped(path):
            continue
        found.append((depth, MANIFEST_NAMES.index(path.name), raw))
    found.sort()
    return [p for _, _, p in found[:MAX_MANIFESTS]]


def tree_markers(paths: Iterable[str]) -> set[str]:
    markers: set[str] = set()
    for raw in paths:
        path = PurePosixPath(raw)
        if _is_skipped(path):
            continue
        marker = _FILE_MARKERS.get(path.suffix.lower())
        if marker:
            markers.add(marker)
        for part in path.parts[:-1][:2]:
            dir_marker = _DIR_MARKERS.get(part.lower())
            if dir_marker:
                markers.add(dir_marker)
    return markers


def _norm(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def parse_manifest(filename: str, text: str) -> set[str]:
    """Return ``dep:<name>`` signals. Never raises on malformed input."""
    if len(text) > MAX_MANIFEST_BYTES:
        text = text[:MAX_MANIFEST_BYTES]
    deps: set[str] = set()
    try:
        if filename in ("package.json", "composer.json"):
            data = json.loads(text)
            if isinstance(data, dict):
                for key in ("dependencies", "devDependencies", "peerDependencies", "require"):
                    section = data.get(key)
                    if isinstance(section, dict):
                        deps.update(_norm(k) for k in section if isinstance(k, str))
        elif filename == "requirements.txt":
            for line in text.splitlines():
                line = line.split("#", 1)[0]
                if line.strip().startswith("-"):
                    continue
                m = _REQ_NAME.match(line)
                if m:
                    deps.add(_norm(m.group(1)))
        elif filename == "pyproject.toml":
            data = tomllib.loads(text)
            project = data.get("project", {}) if isinstance(data, dict) else {}
            specs: list[str] = list(project.get("dependencies", []) or [])
            for group in (project.get("optional-dependencies") or {}).values():
                specs.extend(group or [])
            for group in (data.get("dependency-groups") or {}).values():
                specs.extend(s for s in (group or []) if isinstance(s, str))
            poetry = data.get("tool", {}).get("poetry", {})
            specs.extend(k for k in (poetry.get("dependencies") or {}) if isinstance(k, str))
            for spec in specs:
                if isinstance(spec, str):
                    m = _PEP508_NAME.match(spec)
                    if m:
                        deps.add(_norm(m.group(1)))
    except (ValueError, TypeError, AttributeError, tomllib.TOMLDecodeError):
        pass  # malformed manifest: fall through to substring markers
    lowered = text.lower()
    if filename not in ("package.json", "requirements.txt", "pyproject.toml"):
        for needle, signal in _TEXT_MARKERS.items():
            if needle in lowered:
                deps.add(signal.removeprefix("dep:"))
    return {f"dep:{d}" for d in deps if d and d != "python"}


def build_signals(paths: list[str], manifests: dict[str, str]) -> list[str]:
    signals = tree_markers(paths)
    for path, text in manifests.items():
        name = PurePosixPath(path).name
        signals.add(f"manifest:{name}")
        signals |= parse_manifest(name, text)
    return sorted(signals)
