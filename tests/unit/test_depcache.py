"""Shared dependency cache: eligibility, keys, hit/miss, corruption, limits, isolation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nexus.db.session import Database
from nexus.execution.depcache import (
    DependencyCache,
    cache_env,
    cache_key,
    ineligible,
    is_integrity_error,
    volume_name,
)
from nexus.execution.process import ProcessResult
from nexus.execution.sandbox import NODE_IMAGE, DockerSandbox, StepResult
from nexus.intelligence.profile import build_profile
from nexus.intelligence.scan_service import _run_step  # noqa: PLC2701 - unit under test
from nexus.intelligence.scanners import ScanStep, node_steps, python_steps
from tests.unit.test_repair import settings_for


def npm_project(root: Path, lock: str = '{"lockfileVersion": 3}') -> Path:
    (root / "package.json").write_text('{"name": "x", "version": "1.0.0"}', encoding="utf-8")
    (root / "package-lock.json").write_text(lock, encoding="utf-8")
    return root


class FakeBox:
    def __init__(self) -> None:
        self.volumes: set[str] = set()
        self.destroyed: list[str] = []
        self.sizes: dict[str, float] = {}
        self._docker = "docker"

    def ensure_owned_volume(self, volume: str, _image: str) -> None:
        self.volumes.add(volume)

    def destroy(self, volume: str) -> None:
        self.volumes.discard(volume)
        self.destroyed.append(volume)

    def volume_size_mb(self, volume: str, _image: str) -> float | None:
        return self.sizes.get(volume)

    def _run(self, args: list[str], **_k: Any) -> ProcessResult:
        ok = args[1:3] == ["volume", "inspect"] and args[3] in self.volumes
        return ProcessResult(tuple(args), 0 if ok else 1, "", "")


def make_cache(tmp_path: Path, **env: str) -> tuple[DependencyCache, FakeBox]:
    settings = settings_for(tmp_path, **env)
    db = Database(settings.database_url)
    db.create_all()
    box = FakeBox()
    return DependencyCache(settings, db, box), box  # type: ignore[arg-type]


# ------------------------------------------------------------------ eligibility

def test_only_installs_without_repository_code_may_use_the_cache(tmp_path: Path) -> None:
    root = npm_project(tmp_path)
    assert ineligible("npm", root, root) is None
    assert ineligible("pip", root, root) is None  # NEXUS's own fixed tool install
    (root / "package-lock.json").unlink()
    assert ineligible("npm", root, root) == "no package-lock.json"
    npm_project(root)
    (root / ".npmrc").write_text("git=./evil.sh\n", encoding="utf-8")
    assert ".npmrc present" in str(ineligible("npm", root, root))


def test_npmrc_at_the_workspace_root_also_disables_the_cache(tmp_path: Path) -> None:
    root = tmp_path
    (root / "apps" / "web").mkdir(parents=True)
    member = npm_project(root / "apps" / "web")
    (root / ".npmrc").write_text("registry=https://example.invalid/\n", encoding="utf-8")
    assert ".npmrc present" in str(ineligible("npm", member, root))


def test_pnpm_hooks_and_config_dependencies_disable_the_cache(tmp_path: Path) -> None:
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    assert ineligible("pnpm", tmp_path, tmp_path) is None
    (tmp_path / ".pnpmfile.cjs").write_text("module.exports = {}\n", encoding="utf-8")
    assert ".pnpmfile" in str(ineligible("pnpm", tmp_path, tmp_path))
    (tmp_path / ".pnpmfile.cjs").unlink()
    (tmp_path / "pnpm-workspace.yaml").write_text(
        "packages: ['apps/*']\nconfigDependencies:\n  x: 1.0.0+sha512-abc\n", encoding="utf-8")
    assert "config dependencies" in str(ineligible("pnpm", tmp_path, tmp_path))
    assert ineligible("yarn", tmp_path, tmp_path) == "yarn is not cached"


def test_keys_follow_the_lockfile_bytes_image_and_version() -> None:
    a = cache_key("npm", NODE_IMAGE, b'{"a": 1}')
    assert a == cache_key("npm", NODE_IMAGE, b'{"a": 1}')
    assert a != cache_key("npm", NODE_IMAGE, b'{"a": 2}')
    assert a != cache_key("pnpm", NODE_IMAGE, b'{"a": 1}')
    assert a != cache_key("npm", "node:20", b'{"a": 1}')


def test_cache_environment_per_ecosystem() -> None:
    assert cache_env("npm") == {"npm_config_cache": "/cache/npm"}
    assert cache_env("pnpm")["pnpm_config_store_dir"] == "/cache/store"
    assert cache_env("pip") == {"PIP_CACHE_DIR": "/cache/pip", "PIP_NO_CACHE_DIR": ""}
    assert volume_name("npm") == "nexus-cache-npm-v1"


# ------------------------------------------------------------------ hit / miss / wipe

def test_identical_lockfile_hits_and_a_changed_lockfile_misses(tmp_path: Path) -> None:
    cache, box = make_cache(tmp_path)
    (tmp_path / "p").mkdir()
    proj = npm_project(tmp_path / "p")
    first = cache.acquire("npm", proj, "npm ci", "o/r")
    second = cache.acquire("npm", proj, "npm ci", "o/r")
    assert (first.hit, second.hit) == (False, True)
    assert first.key == second.key
    assert first.mounts == (("nexus-cache-npm-v1", "/cache"),)
    assert box.volumes == {"nexus-cache-npm-v1"}
    (proj / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}', encoding="utf-8")
    third = cache.acquire("npm", proj, "npm ci", "o/r")
    assert not third.hit and third.key != first.key
    stats = cache.stats()
    assert stats["keys"]["npm"] == {"keys": 2, "hits": 1}
    assert stats["counters"] == {"misses": 2, "hits": 1}


def test_wipe_forgets_the_keys_so_the_next_use_is_a_miss(tmp_path: Path) -> None:
    cache, box = make_cache(tmp_path)
    proj = npm_project(tmp_path)
    cache.acquire("npm", proj, "npm ci")
    cache.corrupted("npm", "npm ERR! code EINTEGRITY")
    assert "nexus-cache-npm-v1" in box.destroyed
    assert cache.stats()["keys"] == {}
    assert cache.stats()["counters"]["wiped_integrity"] == 1
    assert not cache.acquire("npm", proj, "npm ci").hit


def test_size_limit_wipes_only_the_ecosystem_over_its_share(tmp_path: Path) -> None:
    cache, box = make_cache(tmp_path, NEXUS_DEP_CACHE_MAX_MB="300")  # 100 MB per ecosystem
    box.volumes |= {"nexus-cache-npm-v1", "nexus-cache-pip-v1"}
    box.sizes = {"nexus-cache-npm-v1": 150.0, "nexus-cache-pip-v1": 20.0}
    report = cache.enforce_limit()
    assert report["wiped"] == ["npm"] and report["share_mb"] == 100
    assert box.volumes == {"nexus-cache-pip-v1"}


def test_cache_can_be_turned_off(tmp_path: Path) -> None:
    cache, _box = make_cache(tmp_path, NEXUS_DEP_CACHE="false")
    assert not cache.enabled


# ------------------------------------------------------------------ step integration

class FakeSession:
    def __init__(self, outputs: list[tuple[int, str]]) -> None:
        self.outputs = outputs
        self.calls: list[dict[str, Any]] = []

    def step(self, name: str, image: str, script: str, **kw: Any) -> StepResult:
        self.calls.append(kw)
        code, err = self.outputs.pop(0)
        return StepResult(name, code, "", err, False, 1.0, True)


def install_step() -> ScanStep:
    return ScanStep("node-install:.", NODE_IMAGE, "npm ci --ignore-scripts", network=True,
                    required=True, analysis=False, cache="npm", cache_dir=".")


def test_install_step_gets_the_cache_and_records_hit_or_miss(tmp_path: Path) -> None:
    cache, _box = make_cache(tmp_path)
    root = npm_project(tmp_path)
    session = FakeSession([(0, ""), (0, "")])
    _result, note = _run_step(session, install_step(), root, cache, "o/r")  # type: ignore[arg-type]
    assert note == {"ecosystem": "npm", "key": note["key"], "result": "miss"}  # type: ignore[index]
    assert session.calls[0]["mounts"] == (("nexus-cache-npm-v1", "/cache"),)
    assert session.calls[0]["env"] == {"npm_config_cache": "/cache/npm"}
    _result, note = _run_step(session, install_step(), root, cache, "o/r")  # type: ignore[arg-type]
    assert note is not None and note["result"] == "hit"


def test_ineligible_project_installs_uncached_and_says_why(tmp_path: Path) -> None:
    cache, box = make_cache(tmp_path)
    root = npm_project(tmp_path)
    (root / ".npmrc").write_text("git=./x\n", encoding="utf-8")
    session = FakeSession([(0, "")])
    _r, note = _run_step(session, install_step(), root, cache, None)  # type: ignore[arg-type]
    assert note is not None and note["result"] == "skipped"
    assert session.calls[0]["mounts"] == () and box.volumes == set()


def test_integrity_failure_wipes_the_cache_and_retries_uncached(tmp_path: Path) -> None:
    cache, box = make_cache(tmp_path)
    root = npm_project(tmp_path)
    session = FakeSession([(1, "npm ERR! code EINTEGRITY sha512 mismatch"), (0, "")])
    result, note = _run_step(session, install_step(), root, cache, None)  # type: ignore[arg-type]
    assert result.ok
    assert note is not None and note["result"] == "corrupt, wiped, retried without cache"
    assert len(session.calls) == 2 and session.calls[1].get("mounts", ()) == ()
    assert "nexus-cache-npm-v1" in box.destroyed


def test_analysis_steps_never_get_the_cache(tmp_path: Path) -> None:
    cache, _box = make_cache(tmp_path)
    root = npm_project(tmp_path)
    lint = ScanStep("eslint:.", NODE_IMAGE, "eslint .", network=False)
    session = FakeSession([(0, "")])
    _r, note = _run_step(session, lint, root, cache, None)  # type: ignore[arg-type]
    assert note is None and session.calls[0]["mounts"] == ()


@pytest.mark.parametrize("text", ["npm ERR! code EINTEGRITY",
                                  "ERR_PNPM_TARBALL_INTEGRITY  Got unexpected checksum",
                                  "THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS"])
def test_integrity_errors_are_recognised(text: str) -> None:
    assert is_integrity_error(text)
    assert not is_integrity_error("npm ERR! code ETIMEDOUT")


def test_planned_steps_mark_only_safe_installs_as_cacheable(tmp_path: Path) -> None:
    npm_project(tmp_path)
    (tmp_path / "requirements.txt").write_text("requests\n", encoding="utf-8")
    (tmp_path / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    profile = build_profile(tmp_path)
    node = [st for p in profile.node for st in node_steps(p, deep=False)]
    py = [st for p in profile.python for st in python_steps(p, run_tests=True)]
    cached = {st.name: st.cache for st in node + py if st.cache}
    assert cached == {"node-install:.": "npm", "python-tools:.": "pip"}
    tools = next(st for st in py if st.name == "python-tools:.")
    assert tools.script.startswith("cd /tmp && python -I -m venv ")  # not from the repo root
    deps = next(st for st in py if st.name.startswith("python-deps"))
    assert deps.cache is None  # project requirements may build sdists: never cached


# ------------------------------------------------------------------ sandbox plumbing

class Recorder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_k: Any) -> ProcessResult:
        self.calls.append(list(args))
        return ProcessResult(tuple(args), 0, "", "")


def test_run_step_mounts_the_cache_and_unsets_blank_defaults() -> None:
    rec = Recorder()
    box = DockerSandbox(runner=rec)
    box.run_step("work", "x", NODE_IMAGE, "true", network=True,
                 env={"PIP_NO_CACHE_DIR": "", "PIP_CACHE_DIR": "/cache/pip"},
                 mounts=[("nexus-cache-pip-v1", "/cache")])
    args = rec.calls[-1]
    assert "type=volume,src=nexus-cache-pip-v1,dst=/cache" in args
    assert not any(a.startswith("PIP_NO_CACHE_DIR") for a in args)
    assert "PIP_CACHE_DIR=/cache/pip" in args
    plain = DockerSandbox(runner=rec)
    plain.run_step("work", "y", NODE_IMAGE, "true", network=False)
    assert "PIP_NO_CACHE_DIR=1" in rec.calls[-1]
    assert not any("nexus-cache" in a for a in rec.calls[-1])


def test_prepare_discards_a_nexus_directory_shipped_by_the_repository(tmp_path: Path) -> None:
    rec = Recorder()
    DockerSandbox(runner=rec).prepare(tmp_path, NODE_IMAGE)
    script = rec.calls[-1][-1]
    assert "rm -rf /work/.git /work/.nexus && mkdir -p /work/.nexus" in script


def test_cache_volume_is_created_owned_by_the_sandbox_user() -> None:
    calls: list[list[str]] = []

    def runner(args: list[str], **_k: Any) -> ProcessResult:
        calls.append(list(args))
        missing = args[1:3] == ["volume", "inspect"]
        return ProcessResult(tuple(args), 1 if missing else 0, "", "")

    DockerSandbox(runner=runner).ensure_owned_volume("nexus-cache-npm-v1", NODE_IMAGE)
    joined = [" ".join(c) for c in calls]
    assert any("volume create --label nexus=cache nexus-cache-npm-v1" in j for j in joined)
    assert any(j.endswith("chown 10001:10001 /cache") for j in joined)
