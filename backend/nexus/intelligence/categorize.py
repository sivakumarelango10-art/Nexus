"""Deterministic repository categorisation and operational (safety) classification.

Both return reasons so every decision is explainable in the dashboard and audit log.
See DECISION_LOG ADR-007.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from nexus.github.discovery import RepoSnapshot

CATEGORIES = (
    "web_application",
    "backend_system",
    "ai_application",
    "data_engineering",
    "developer_utility",
    "three_d_application",
    "mobile_application",
    "experimental",
    "unknown",
)

OPERATIONAL_CLASSES = (
    "active_development",
    "stable_production",
    "experimental",
    "archived",
    "read_only",
    "restricted",
    "nexus_created",
)

# keyword → weight, per category. Matched as whole words over name/description/topics.
_KEYWORDS: dict[str, dict[str, float]] = {
    "ai_application": {
        "ai": 2, "llm": 3, "gpt": 2, "gemini": 2, "ollama": 3, "langchain": 3, "rag": 2,
        "agent": 2, "agents": 2, "chatbot": 2, "ml": 2, "machine-learning": 3, "nlp": 2,
        "openai": 2, "claude": 2, "transformer": 2, "embedding": 2, "neural": 2, "genai": 3,
    },
    "three_d_application": {
        "3d": 3, "threejs": 3, "three": 1, "r3f": 3, "webgl": 3, "blender": 3, "glb": 2,
        "shader": 2, "unity": 2, "unreal": 2, "game": 2, "metaverse": 2, "vr": 2, "ar": 1,
    },
    "mobile_application": {
        "android": 3, "ios": 3, "flutter": 3, "react-native": 3, "expo": 2, "mobile": 2,
        "kotlin": 1, "swift": 1, "apk": 2,
    },
    "data_engineering": {
        "etl": 3, "pipeline": 1, "data": 1, "analytics": 2, "dataset": 2, "pandas": 2,
        "spark": 3, "airflow": 3, "dbt": 3, "warehouse": 2, "sql": 1, "jupyter": 2,
    },
    "backend_system": {
        "api": 2, "backend": 3, "server": 2, "nestjs": 3, "express": 2, "fastapi": 3,
        "django": 2, "flask": 2, "spring": 3, "microservice": 3, "graphql": 2, "rest": 1,
    },
    "web_application": {
        "web": 2, "website": 3, "nextjs": 3, "next": 1, "react": 2, "angular": 3, "vue": 3,
        "svelte": 3, "frontend": 3, "portfolio": 2, "landing": 2, "dashboard": 2, "shop": 2,
        "ecommerce": 3, "store": 1, "app": 1, "tailwind": 2,
    },
    "developer_utility": {
        "cli": 3, "tool": 2, "tools": 2, "utility": 3, "utils": 2, "script": 2, "scripts": 2,
        "automation": 2, "bot": 1, "extension": 2, "plugin": 2, "sdk": 2, "library": 2,
        "dotfiles": 3, "template": 1,
    },
    "experimental": {
        "test": 2, "demo": 2, "poc": 3, "prototype": 3, "experiment": 3, "playground": 3,
        "sandbox": 2, "practice": 2, "learning": 2, "tutorial": 2, "hello": 2, "sample": 2,
    },
}

_LANGUAGE_HINTS: dict[str, tuple[str, float]] = {
    "TypeScript": ("web_application", 1.0),
    "JavaScript": ("web_application", 1.0),
    "HTML": ("web_application", 1.5),
    "CSS": ("web_application", 1.5),
    "Vue": ("web_application", 2.0),
    "Svelte": ("web_application", 2.0),
    "Jupyter Notebook": ("data_engineering", 2.0),
    "Dart": ("mobile_application", 2.0),
    "Kotlin": ("mobile_application", 1.5),
    "Swift": ("mobile_application", 1.5),
    "Objective-C": ("mobile_application", 1.5),
    "Java": ("backend_system", 1.0),
    "Go": ("backend_system", 1.0),
    "PHP": ("backend_system", 1.0),
    "Shell": ("developer_utility", 1.5),
    "PowerShell": ("developer_utility", 1.5),
    "GLSL": ("three_d_application", 2.0),
    "C#": ("three_d_application", 0.5),
    "Python": ("ai_application", 0.5),
}

_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

ACTIVE_WINDOW = timedelta(days=60)


@dataclass(frozen=True)
class Classification:
    value: str
    confidence: float
    reasons: list[str]


def _tokens(snap: RepoSnapshot) -> set[str]:
    text = " ".join(
        [snap.name.replace("_", "-"), snap.description or "", " ".join(snap.topics)]
    ).lower()
    words = set(_WORD.findall(text))
    # also split hyphenated names ("smart-travel" → "smart", "travel")
    for word in list(words):
        words.update(part for part in word.split("-") if part)
    return words


def categorize(snap: RepoSnapshot, languages: dict[str, int] | None = None) -> Classification:
    scores: dict[str, float] = dict.fromkeys(CATEGORIES, 0.0)
    reasons: dict[str, list[str]] = {c: [] for c in CATEGORIES}
    words = _tokens(snap)

    for category, keywords in _KEYWORDS.items():
        for word, weight in keywords.items():
            if word in words:
                scores[category] += weight
                reasons[category].append(f"keyword '{word}'")

    lang_candidates = [snap.primary_language] if snap.primary_language else []
    if languages:
        total = sum(languages.values()) or 1
        lang_candidates += [lang for lang, b in languages.items() if b / total >= 0.15]
    for lang in dict.fromkeys(lang_candidates):
        hint = _LANGUAGE_HINTS.get(lang)
        if hint:
            scores[hint[0]] += hint[1]
            reasons[hint[0]].append(f"language {lang}")

    best = max(scores, key=lambda c: (scores[c], -CATEGORIES.index(c)))
    total_score = sum(scores.values())
    if scores[best] <= 0:
        return Classification("unknown", 0.0, ["no matching signals"])
    confidence = round(min(1.0, scores[best] / max(total_score, 1.0)) * min(1.0, scores[best] / 3),
                       2)
    return Classification(best, confidence, reasons[best])


def classify_operational(
    snap: RepoSnapshot, owner: str, now: datetime | None = None
) -> Classification:
    """Conservative safety class: anything uncertain lands in a *more* protected class."""
    now = now or datetime.now(UTC)
    if snap.is_archived:
        return Classification("archived", 1.0, ["repository is archived"])
    if snap.is_disabled:
        return Classification("restricted", 1.0, ["repository is disabled"])
    if snap.can_push is None:
        return Classification("read_only", 1.0, ["push permission unknown (anonymous scope)"])
    if snap.can_push is False:
        return Classification("read_only", 1.0, ["token has no push permission"])
    if snap.owner.lower() != owner.lower():
        return Classification("restricted", 1.0, [f"owned by {snap.owner}, not {owner}"])
    if snap.is_fork:
        return Classification("restricted", 0.9, ["fork of an upstream project"])
    if "nexus-created" in snap.topics:
        return Classification("nexus_created", 1.0, ["topic 'nexus-created'"])
    if snap.homepage:
        return Classification(
            "stable_production", 0.6, ["has a homepage/deployment URL — treated as production"]
        )
    if snap.pushed_at and now - snap.pushed_at <= ACTIVE_WINDOW:
        return Classification("active_development", 0.8, ["pushed within the last 60 days"])
    return Classification("experimental", 0.5, ["no recent pushes and no deployment URL"])
