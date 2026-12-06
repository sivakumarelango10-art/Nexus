"""Deterministic repository categorisation and operational (safety) classification.

Both return reasons so every decision is explainable in the dashboard and audit log.
See DECISION_LOG ADR-007.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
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
        "3d": 4, "threejs": 3, "three": 1, "r3f": 3, "webgl": 3, "blender": 3, "glb": 2,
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

# Language → (category, weight). Contribution = weight × code share × 3; < 10 % share ignored.
# Markup is down-weighted: almost every project ships some HTML/CSS.
_LANGUAGE_HINTS: dict[str, tuple[str, float]] = {
    "TypeScript": ("web_application", 1.0),
    "JavaScript": ("web_application", 1.0),
    "Vue": ("web_application", 1.2),
    "Svelte": ("web_application", 1.2),
    "Astro": ("web_application", 1.2),
    "HTML": ("web_application", 0.6),
    "CSS": ("web_application", 0.6),
    "SCSS": ("web_application", 0.6),
    "Python": ("backend_system", 0.8),
    "Java": ("backend_system", 1.2),
    "Go": ("backend_system", 1.2),
    "PHP": ("backend_system", 1.0),
    "Ruby": ("backend_system", 1.0),
    "C#": ("backend_system", 0.8),
    "Rust": ("developer_utility", 0.8),
    "Shell": ("developer_utility", 1.2),
    "PowerShell": ("developer_utility", 1.2),
    "Batchfile": ("developer_utility", 1.0),
    "Jupyter Notebook": ("data_engineering", 1.5),
    "R": ("data_engineering", 1.5),
    "Dart": ("mobile_application", 1.5),
    "Kotlin": ("mobile_application", 1.2),
    "Swift": ("mobile_application", 1.5),
    "Objective-C": ("mobile_application", 1.5),
    "GLSL": ("three_d_application", 2.0),
    "HLSL": ("three_d_application", 2.0),
    "ShaderLab": ("three_d_application", 2.0),
}
MIN_LANGUAGE_SHARE = 0.10

# Dependency / file-tree signals (see nexus.intelligence.stack) → (category, weight).
_SIGNAL_WEIGHTS: dict[str, tuple[str, float]] = {}


def _register(category: str, weight: float, *names: str) -> None:
    for name in names:
        _SIGNAL_WEIGHTS[name] = (category, weight)


_register("ai_application", 5,
          "dep:openai", "dep:anthropic", "dep:@anthropic-ai/sdk", "dep:google-genai",
          "dep:google-generativeai", "dep:@google/genai", "dep:@google/generative-ai",
          "dep:langchain", "dep:langchain-core", "dep:langchain-openai", "dep:langgraph",
          "dep:llama-index", "dep:ollama", "dep:groq", "dep:groq-sdk", "dep:transformers",
          "dep:torch", "dep:tensorflow", "dep:keras", "dep:sentence-transformers",
          "dep:chromadb", "dep:faiss-cpu", "dep:ai", "dep:crewai", "dep:pyautogen",
          "dep:huggingface-hub", "dep:@huggingface/inference", "dep:litellm",
          "dep:pinecone-client", "dep:@pinecone-database/pinecone", "dep:deeplearning4j",
          "dep:ollama-js", "dep:@xenova/transformers", "dep:@mlc-ai/web-llm",
          "dep:@modelcontextprotocol/sdk", "dep:fastmcp")
_register("ai_application", 4, "dep:mcp")
_register("ai_application", 3, "dep:scikit-learn", "dep:tiktoken", "dep:spacy", "dep:nltk")
_register("three_d_application", 5,
          "dep:@react-three/fiber", "dep:@react-three/drei",
          "dep:@babylonjs/core", "dep:babylonjs", "dep:aframe", "dep:playcanvas", "dep:bevy",
          "file:blend")
# Plain three.js is often a single widget (e.g. a globe); a 3D framework or assets weigh more.
_register("three_d_application", 4, "dep:three")
_register("three_d_application", 3, "file:glb", "dep:cannon-es", "dep:@react-three/rapier",
          "dep:postprocessing", "dep:@react-three/postprocessing")
_register("three_d_application", 2, "file:shader", "file:3d_model")
_register("mobile_application", 6,
          "dep:react-native", "dep:expo", "dep:flutter", "dep:android", "dep:@capacitor/core",
          "dep:@ionic/react", "dep:@ionic/angular")
_register("mobile_application", 3, "dir:android", "dir:ios", "file:apk")
_register("backend_system", 3,
          "dep:fastapi", "dep:flask", "dep:django", "dep:express", "dep:@nestjs/core",
          "dep:koa", "dep:hono", "dep:fastify", "dep:spring-boot", "dep:gin", "dep:fiber",
          "dep:actix-web", "dep:axum", "dep:laravel", "dep:symfony")
_register("backend_system", 1.5,
          "dep:uvicorn", "dep:sqlalchemy", "dep:celery", "dep:@prisma/client",
          "dep:mongoose", "dep:psycopg2", "dep:psycopg2-binary", "dep:pg")
_register("web_application", 2,
          "dep:next", "dep:react", "dep:vue", "dep:@angular/core", "dep:svelte",
          "dep:@sveltejs/kit", "dep:astro", "dep:nuxt", "dep:gatsby", "dep:@remix-run/react")
_register("web_application", 1, "dep:vite", "dep:tailwindcss")
_register("data_engineering", 3,
          "dep:pandas", "dep:polars", "dep:pyspark", "dep:apache-airflow", "dep:dbt-core",
          "dep:jupyter", "file:notebook")
_register("data_engineering", 1.5, "dep:numpy", "dep:matplotlib", "dep:seaborn",
          "dep:plotly", "dep:streamlit")
_register("developer_utility", 3, "dep:commander", "dep:yargs", "dep:click", "dep:typer",
          "dep:@types/vscode", "dep:oclif", "dep:@oclif/core")
_register("developer_utility", 2, "dep:electron", "dep:inquirer")

_SIGNAL_PREFIXES: tuple[tuple[str, str, float], ...] = (
    ("dep:@ai-sdk/", "ai_application", 5),
    ("dep:@langchain/", "ai_application", 5),
    ("dep:langchain-", "ai_application", 4),
    ("dep:@react-three/", "three_d_application", 3),
)
MAX_SIGNAL_SCORE_PER_CATEGORY = 10.0

# Specialised categories win over generic web/backend when backed by real dependency evidence:
# a Next.js app built around an LLM is an AI application, not "just a website".
SPECIALISED = ("ai_application", "three_d_application", "mobile_application",
               "data_engineering")
SPECIALISED_EVIDENCE = 5.0

_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

ACTIVE_WINDOW = timedelta(days=60)


@dataclass(frozen=True)
class Classification:
    value: str
    confidence: float
    reasons: list[str]
    tags: list[str] = field(default_factory=list)  # secondary categories (multi-stack repos)


TAG_MIN_EVIDENCE = 3.0
TAG_MIN_SHARE_OF_BEST = 0.5


def _tokens(snap: RepoSnapshot) -> set[str]:
    name = _CAMEL.sub(" ", snap.name).replace("_", "-")  # "MaamAI" -> "Maam AI"
    text = " ".join([name, snap.description or "", " ".join(snap.topics)]).lower()
    words = set(_WORD.findall(text))
    # also split hyphenated words ("smart-travel" -> "smart", "travel")
    for word in list(words):
        words.update(part for part in word.split("-") if part)
    if "3d" in snap.name.lower():  # "Hermes3D"
        words.add("3d")
    return words


def _signal_weight(signal: str) -> tuple[str, float] | None:
    hit = _SIGNAL_WEIGHTS.get(signal)
    if hit:
        return hit
    for prefix, category, weight in _SIGNAL_PREFIXES:
        if signal.startswith(prefix):
            return category, weight
    return None


def categorize(
    snap: RepoSnapshot,
    languages: dict[str, int] | None = None,
    signals: list[str] | None = None,
) -> Classification:
    scores: dict[str, float] = dict.fromkeys(CATEGORIES, 0.0)
    evidence: dict[str, float] = dict.fromkeys(CATEGORIES, 0.0)  # dependency/file evidence
    reasons: dict[str, list[str]] = {c: [] for c in CATEGORIES}

    # 1. Name, description and topics.
    words = _tokens(snap)
    for category, keywords in _KEYWORDS.items():
        for word, weight in keywords.items():
            if word in words:
                scores[category] += weight
                reasons[category].append(f"keyword '{word}'")

    # 2. Language mix, weighted by share of code.
    shares: dict[str, float] = {}
    if languages:
        total = sum(languages.values()) or 1
        shares = {lang: b / total for lang, b in languages.items()}
    elif snap.primary_language:
        shares = {snap.primary_language: 1.0}
    for lang, share in sorted(shares.items(), key=lambda kv: -kv[1]):
        hint = _LANGUAGE_HINTS.get(lang)
        if hint and share >= MIN_LANGUAGE_SHARE:
            scores[hint[0]] += hint[1] * share * 3
            reasons[hint[0]].append(f"language {lang} {share:.0%}")

    # 3. Dependencies and file-tree markers (strongest evidence).
    for signal in signals or []:
        hit = _signal_weight(signal)
        if hit is None:
            continue
        category, weight = hit
        room = MAX_SIGNAL_SCORE_PER_CATEGORY - evidence[category]
        if room <= 0:
            continue
        added = min(weight, room)
        evidence[category] += added
        scores[category] += added
        reasons[category].append(signal)

    if max(scores.values()) <= 0:
        return Classification("unknown", 0.0, ["no matching signals"])

    def rank(c: str) -> tuple[float, int]:
        return scores[c], -CATEGORIES.index(c)

    best = max(CATEGORIES, key=rank)
    specialised = [c for c in SPECIALISED if evidence[c] >= SPECIALISED_EVIDENCE]
    if specialised and best not in specialised:
        best = max(specialised, key=rank)
        reasons[best].append("specialised dependency evidence outranks generic web/backend")

    total_score = sum(scores.values())
    share_of_score = scores[best] / total_score
    # Names and languages alone never claim high confidence.
    confidence = 0.6 + 0.4 * share_of_score if evidence[best] > 0 else 0.5 * share_of_score
    tags = [
        c for c in sorted(CATEGORIES, key=rank, reverse=True)
        if c not in (best, "unknown", "experimental")
        and (evidence[c] >= TAG_MIN_EVIDENCE or scores[c] >= TAG_MIN_SHARE_OF_BEST * scores[best])
        and scores[c] > 0
    ]
    return Classification(best, round(min(confidence, 1.0), 2), reasons[best], tags)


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
