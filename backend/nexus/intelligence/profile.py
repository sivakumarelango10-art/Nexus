"""Technology profile of a local checkout (read-only filesystem inspection).

The profile decides which scanners apply. Repository files are untrusted data: we only read
manifests with safe parsers and never execute anything on the host.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from nexus.intelligence.stack import build_signals, select_manifests

_SKIP = {"node_modules", ".git", ".next", "dist", "build", "out", ".venv", "venv", "__pycache__",
         "coverage", ".turbo", "vendor", "target"}
MAX_FILES = 20_000

_EXT_LANG = {
    ".py": "Python", ".ts": "TypeScript", ".tsx": "TypeScript", ".js": "JavaScript",
    ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".java": "Java",
    ".go": "Go", ".rs": "Rust", ".php": "PHP", ".dart": "Dart", ".kt": "Kotlin",
    ".html": "HTML", ".css": "CSS", ".vue": "Vue", ".svelte": "Svelte",
    ".sql": "SQL", ".sh": "Shell", ".bash": "Shell", ".zsh": "Shell",
    ".ps1": "PowerShell", ".psm1": "PowerShell", ".psd1": "PowerShell",
    ".c": "C", ".h": "C", ".cpp": "C++", ".hpp": "C++", ".cc": "C++", ".hh": "C++",
    ".rb": "Ruby", ".cs": "C#", ".tf": "Terraform", ".tfvars": "Terraform",
    ".hcl": "HCL", ".swift": "Swift", ".scala": "Scala", ".lua": "Lua",
    ".r": "R", ".pl": "Perl", ".pm": "Perl", ".ex": "Elixir", ".exs": "Elixir",
    ".erl": "Erlang", ".hs": "Haskell",
}
_DOC_EXTS = frozenset({".md", ".rst", ".txt", ".adoc"})
_DOC_ASSET_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico"})
_DOC_META_STEMS = frozenset({
    "readme", "license", "licence", "copying", "notice",
    "authors", "contributors", "changelog", "codeowners",
})
_GIT_META_NAMES = frozenset({".gitignore", ".gitattributes", ".gitkeep", ".editorconfig"})
_DOCKERFILE_NAMES = frozenset({"dockerfile", "containerfile"})
_INFRA_NAMES = frozenset({
    "makefile", "gnumakefile", "jenkinsfile", "vagrantfile", "procfile",
    "compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml",
    "tiltfile", "skaffold.yaml", "skaffold.yml", "chart.yaml", "helmfile.yaml",
    "terragrunt.hcl", "pulumi.yaml", "pulumi.yml",
})
_INFRA_DOTDIRS = frozenset({
    ".github", ".gitlab", ".circleci", ".devcontainer", ".terraform", ".kube",
})


def _is_pure_doc_file(rel: str) -> bool:
    """True only for plain documentation, license/readme metadata, git meta, or passive images."""
    p = Path(rel)
    name_low = p.name.lower()
    ext = p.suffix.lower()
    if ext in _DOC_EXTS:
        return True
    if name_low in _GIT_META_NAMES:
        return True
    if ext in _DOC_ASSET_EXTS:
        return True
    return ext == "" and any(name_low.startswith(s) for s in _DOC_META_STEMS)


def _has_hidden_infra_files(root: Path) -> bool:
    for dname in _INFRA_DOTDIRS:
        sub = root / dname
        if sub.is_dir():
            for _dp, _dn, fns in os.walk(sub):
                if fns:
                    return True
    return False


@dataclass
class NodeProject:
    path: str  # relative directory containing package.json ("" = root)
    package_manager: str  # npm | pnpm | yarn | bun
    has_lockfile: bool
    scripts: dict[str, str] = field(default_factory=dict)
    has_typescript: bool = False
    has_tsconfig: bool = False
    has_eslint: bool = False
    test_runner: str | None = None  # vitest | jest | other | None
    prisma_schema: str | None = None  # schema path relative to the project, if Prisma is used
    # member of the root's pnpm/yarn/npm workspace: installed by the root, never on its own
    workspace_member: bool = False
    # declared version specs, e.g. {"prisma": "8.0.0-rc.13", "@prisma/client": "^7.10.0"}
    prisma_versions: dict[str, str] = field(default_factory=dict)


@dataclass
class PythonProject:
    path: str
    manager: str  # pip | uv | poetry
    requirement_files: list[str] = field(default_factory=list)
    has_pyproject: bool = False
    has_tests: bool = False
    has_typecheck: bool = False
    typecheck_tool: str | None = None


@dataclass
class JavaProject:
    path: str  # relative directory containing pom.xml / build.gradle(.kts)
    build_tool: str  # maven | gradle
    has_wrapper: bool = False
    has_tests: bool = False
    has_static_plugin: bool = False  # spotbugs | checkstyle | pmd
    static_tool: str | None = None  # spotbugs | checkstyle | pmd
    spring_boot: bool = False


@dataclass
class TechProfile:
    languages: dict[str, int] = field(default_factory=dict)  # file counts
    signals: list[str] = field(default_factory=list)
    node: list[NodeProject] = field(default_factory=list)
    python: list[PythonProject] = field(default_factory=list)
    java_projects: list[JavaProject] = field(default_factory=list)
    java: bool = False
    dockerfile: bool = False
    file_count: int = 0
    doc_count: int = 0
    has_non_doc_files: bool = False
    docs_only: bool = False
    truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _walk(root: Path) -> tuple[list[str], bool]:
    paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP and not d.startswith(".")]
        rel = Path(dirpath).relative_to(root)
        for name in filenames:
            paths.append((rel / name).as_posix() if str(rel) != "." else name)
            if len(paths) >= MAX_FILES:
                return paths, True
    return paths, False


def _read(path: Path, limit: int = 200_000) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def build_profile(root: Path) -> TechProfile:
    paths, truncated = _walk(root)
    profile = TechProfile(file_count=len(paths), truncated=truncated)
    for p in paths:
        path_obj = Path(p)
        ext = path_obj.suffix.lower()
        name_low = path_obj.name.lower()
        lang = _EXT_LANG.get(ext)
        is_doc_entry = ext in _DOC_EXTS or (
            ext == "" and name_low.startswith("readme")
        )
        if lang:
            profile.languages[lang] = profile.languages.get(lang, 0) + 1
            profile.has_non_doc_files = True
        elif is_doc_entry:
            profile.doc_count += 1
        elif not _is_pure_doc_file(p):
            profile.has_non_doc_files = True
        if name_low in _INFRA_NAMES or name_low.startswith("dockerfile"):
            profile.has_non_doc_files = True
    names = set(paths)
    manifests = {m: _read(root / m) for m in select_manifests(paths)}
    profile.signals = build_signals(paths, manifests)
    profile.dockerfile = any(
        Path(p).name.lower() in _DOCKERFILE_NAMES
        or Path(p).name.lower().startswith("dockerfile.")
        for p in paths
    )
    if profile.dockerfile or _has_hidden_infra_files(root):
        profile.has_non_doc_files = True
    java_dirs: dict[str, JavaProject] = {}
    for p in sorted(
        (q for q in paths if Path(q).name in ("pom.xml", "build.gradle", "build.gradle.kts")
         and len(Path(q).parts) <= 4),
        key=lambda x: (len(Path(x).parts), x),
    ):
        directory = Path(p).parent.as_posix()
        directory = "" if directory == "." else directory
        if directory in java_dirs:
            continue
        prefix = f"{directory}/" if directory else ""
        manifest_low = _read(root / p).lower()
        is_maven = Path(p).name == "pom.xml"
        static_tool = (
            "spotbugs" if "spotbugs" in manifest_low
            else "checkstyle" if "checkstyle" in manifest_low
            else "pmd" if "pmd" in manifest_low
            else None
        )
        has_tests = any(
            q.startswith(f"{prefix}src/test/")
            and Path(q).suffix.lower() in (".java", ".kt")
            for q in paths
        )
        has_wrapper = (
            f"{prefix}mvnw" in names or f"{prefix}mvnw.cmd" in names
            if is_maven
            else f"{prefix}gradlew" in names or f"{prefix}gradlew.bat" in names
        )
        java_dirs[directory] = JavaProject(
            path=directory,
            build_tool="maven" if is_maven else "gradle",
            has_wrapper=has_wrapper,
            has_tests=has_tests,
            has_static_plugin=static_tool is not None,
            static_tool=static_tool,
            spring_boot="spring-boot" in manifest_low,
        )
    profile.java_projects = list(java_dirs.values())
    profile.java = bool(profile.java_projects) or any(
        Path(p).name in ("pom.xml", "build.gradle", "build.gradle.kts") for p in paths
    )

    root_pkg: dict[str, object] = {}
    if "package.json" in names:
        try:
            loaded = json.loads(_read(root / "package.json"))
            root_pkg = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            root_pkg = {}
    is_workspace = "pnpm-workspace.yaml" in names or bool(root_pkg.get("workspaces"))
    root_manager: tuple[str, bool] | None = None
    # root first: a workspace's members depend on the root install
    for pkg in sorted((p for p in paths if Path(p).name == "package.json"
                       and len(Path(p).parts) <= 3), key=lambda x: (len(Path(x).parts), x)):
        directory = Path(pkg).parent.as_posix()
        directory = "" if directory == "." else directory
        prefix = f"{directory}/" if directory else ""
        try:
            data = json.loads(_read(root / pkg))
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        deps: dict[str, object] = {}
        for key in ("dependencies", "devDependencies"):
            if isinstance(data.get(key), dict):
                deps.update(data[key])
        scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
        manager = "npm"
        lock = False
        for lockfile, mgr in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"),
                              ("bun.lockb", "bun"), ("package-lock.json", "npm")):
            if f"{prefix}{lockfile}" in names:
                manager, lock = mgr, True
                break
        member = bool(directory) and is_workspace and not lock and root_manager is not None
        if not directory:
            root_manager = (manager, lock)
        elif member and root_manager is not None:
            manager, lock = root_manager
        runner = "vitest" if "vitest" in deps else "jest" if "jest" in deps else None
        test_script = str(scripts.get("test", "")) if scripts else ""
        if runner is None and test_script and "no test specified" not in test_script:
            runner = "other"
        prisma_schema: str | None = None
        if "@prisma/client" in deps and "prisma" in deps:
            cfg = data.get("prisma")
            custom = cfg.get("schema") if isinstance(cfg, dict) else None
            for candidate in ([str(custom)] if isinstance(custom, str) else []) + [
                    "prisma/schema.prisma", "schema.prisma"]:
                rel = Path(candidate).as_posix()
                if not rel.startswith(("/", "../")) and f"{prefix}{rel}" in names:
                    prisma_schema = rel
                    break
        profile.node.append(NodeProject(
            path=directory, package_manager=manager, has_lockfile=lock,
            scripts={str(k): str(v) for k, v in (scripts or {}).items()},
            has_typescript="typescript" in deps,
            has_tsconfig=f"{prefix}tsconfig.json" in names,
            has_eslint="eslint" in deps,
            test_runner=runner,
            prisma_schema=prisma_schema,
            workspace_member=member,
            prisma_versions={k: str(deps[k]) for k in ("prisma", "@prisma/client")
                             if k in deps},
        ))

    py_dirs: dict[str, PythonProject] = {}
    for p in paths:
        name = Path(p).name
        if name not in ("requirements.txt", "pyproject.toml") or len(Path(p).parts) > 3:
            continue
        directory = Path(p).parent.as_posix()
        directory = "" if directory == "." else directory
        proj = py_dirs.setdefault(directory, PythonProject(path=directory, manager="pip"))
        if name == "requirements.txt":
            proj.requirement_files.append(p)
        else:
            proj.has_pyproject = True
            text = _read(root / p)
            if "[tool.poetry" in text:
                proj.manager = "poetry"
            elif (root / directory / "uv.lock").exists():
                proj.manager = "uv"
            if "[tool.pyright" in text:
                proj.has_typecheck = True
                proj.typecheck_tool = "pyright"
            elif "[tool.mypy" in text:
                proj.has_typecheck = True
                proj.typecheck_tool = "mypy"
    for proj in py_dirs.values():
        prefix = f"{proj.path}/" if proj.path else ""
        if not proj.has_typecheck:
            if f"{prefix}pyrightconfig.json" in names:
                proj.has_typecheck = True
                proj.typecheck_tool = "pyright"
            elif f"{prefix}mypy.ini" in names or f"{prefix}.mypy.ini" in names:
                proj.has_typecheck = True
                proj.typecheck_tool = "mypy"
        proj.has_tests = any(
            q.startswith(prefix) and (Path(q).name.startswith("test_") or Path(q).name.endswith(
                "_test.py")) and q.endswith(".py")
            for q in paths
        )
    profile.python = sorted(py_dirs.values(), key=lambda x: x.path)
    profile.docs_only = bool(
        profile.doc_count > 0
        and not profile.has_non_doc_files
        and not profile.python
        and not profile.node
        and not profile.java
        and not profile.dockerfile
        and not profile.languages
    )
    return profile
