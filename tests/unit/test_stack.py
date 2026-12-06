import json

from nexus.intelligence.stack import (
    MAX_MANIFESTS,
    build_signals,
    parse_manifest,
    select_manifests,
    tree_markers,
)


def test_select_manifests_prefers_shallow_and_skips_vendored() -> None:
    paths = [
        "node_modules/react/package.json",
        "apps/web/package.json",
        "package.json",
        "backend/requirements.txt",
        "a/b/c/package.json",  # too deep
        "examples/demo/package.json",
        ".github/package.json",
    ]
    assert select_manifests(paths) == [
        "package.json", "backend/requirements.txt", "apps/web/package.json"
    ]


def test_select_manifests_is_capped() -> None:
    paths = [f"svc{i}/package.json" for i in range(10)]
    assert len(select_manifests(paths)) == MAX_MANIFESTS


def test_package_json_all_dependency_sections() -> None:
    text = json.dumps({"dependencies": {"next": "15", "@react-three/fiber": "9"},
                       "devDependencies": {"Vitest": "3"}, "peerDependencies": {"three": "*"}})
    assert parse_manifest("package.json", text) == {
        "dep:next", "dep:@react-three/fiber", "dep:vitest", "dep:three"
    }


def test_requirements_txt() -> None:
    text = (
        "# comment\nfastapi[all]==0.115\n-r base.txt\ngoogle_genai>=1\n\n"
        "ollama ; python_version>'3'\n"
    )
    assert parse_manifest("requirements.txt", text) == {
        "dep:fastapi", "dep:google-genai", "dep:ollama"
    }


def test_pyproject_pep621_poetry_and_groups() -> None:
    text = """
[project]
dependencies = ["langchain>=0.3", "httpx"]
[project.optional-dependencies]
ml = ["torch"]
[dependency-groups]
dev = ["pytest"]
[tool.poetry.dependencies]
python = "^3.12"
pandas = "*"
"""
    assert parse_manifest("pyproject.toml", text) == {
        "dep:langchain", "dep:httpx", "dep:torch", "dep:pytest", "dep:pandas"
    }


def test_jvm_and_flutter_markers() -> None:
    pom = "<artifactId>spring-boot-starter-web</artifactId>"
    assert "dep:spring-boot" in parse_manifest("pom.xml", pom)
    assert "dep:flutter" in parse_manifest("pubspec.yaml", "dependencies:\n  flutter:\n    sdk: x")


def test_malformed_manifests_never_raise() -> None:
    assert parse_manifest("package.json", "{not json") == set()
    assert parse_manifest("pyproject.toml", "[[[") == set()
    assert parse_manifest("package.json", json.dumps(["list", "not", "object"])) == set()


def test_tree_markers() -> None:
    paths = ["public/models/avatar.glb", "art/scene.blend", "android/app/build.gradle",
             "node_modules/x/model.glb", "notebooks/eda.ipynb"]
    assert tree_markers(paths) == {"file:glb", "file:blend", "dir:android", "file:notebook"}


def test_build_signals_combines_everything() -> None:
    signals = build_signals(
        ["package.json", "public/a.glb"],
        {"package.json": json.dumps({"dependencies": {"three": "1"}})},
    )
    assert signals == ["dep:three", "file:glb", "manifest:package.json"]
