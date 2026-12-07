"""Docker sandbox for untrusted repository code (SECURITY_MODEL §5).

Lifecycle per job:
  1. ``prepare``: a throw-away *root* container with only CHOWN/DAC_OVERRIDE/FOWNER copies the
     read-only source mount into a fresh named volume, drops ``.git`` and hands ownership to the
     unprivileged sandbox user. No repository code runs in this step.
  2. ``step(network=True)``: dependency installation only (scripts disabled where the tool allows).
  3. ``step(network=False)``: anything that executes repository code (tests, builds, linters).
  4. ``destroy``: volume removed.

Every step: non-root uid 10001, ``--cap-drop ALL``, ``no-new-privileges``, read-only root FS,
tmpfs /tmp, CPU/memory/pids limits, wall-clock timeout (container killed), no host mounts
other than the read-only source during prepare, never the Docker socket.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from nexus.execution.process import ProcessResult, run

SANDBOX_UID = "10001:10001"
PYTHON_IMAGE = "python:3.12-slim-bookworm"
NODE_IMAGE = "node:22-bookworm-slim"

Runner = Callable[..., ProcessResult]


class SandboxError(RuntimeError):
    pass


class SandboxUnavailable(SandboxError):
    """Docker itself is not reachable: an environment problem, not a property of the
    repository. Work that needs the sandbox waits for it instead of being recorded as failed."""


@dataclass(frozen=True)
class SandboxLimits:
    cpus: float = 2.0
    memory: str = "4g"
    pids: int = 512
    timeout_s: int = 900
    tmp_size: str = "1g"


@dataclass
class StepResult:
    name: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float
    network: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def summary(self) -> dict[str, object]:
        return {"name": self.name, "exit_code": self.exit_code, "timed_out": self.timed_out,
                "duration_s": round(self.duration_s, 1), "network": self.network}


@dataclass
class SandboxSession:
    sandbox: DockerSandbox
    volume: str
    steps: list[StepResult] = field(default_factory=list)

    def step(self, name: str, image: str, script: str, *, network: bool,
             env: Mapping[str, str] | None = None, timeout_s: int | None = None,
             mounts: Sequence[tuple[str, str]] = ()) -> StepResult:
        result = self.sandbox.run_step(self.volume, name, image, script, network=network,
                                       env=env, timeout_s=timeout_s, mounts=mounts)
        self.steps.append(result)
        return result


class DockerSandbox:
    def __init__(self, limits: SandboxLimits | None = None, runner: Runner = run,
                 docker: str = "docker") -> None:
        self.limits = limits or SandboxLimits()
        self._run = runner
        self._docker = docker

    # ------------------------------------------------------------------ helpers
    def available(self) -> bool:
        return self._run([self._docker, "info", "--format", "{{.ServerVersion}}"],
                         timeout_s=20).ok

    def image_present(self, image: str) -> bool:
        return self._run([self._docker, "image", "inspect", image], timeout_s=20).ok

    def ensure_image(self, image: str) -> None:
        if not self.image_present(image):
            pulled = self._run([self._docker, "pull", image], timeout_s=900)
            if not pulled.ok:
                raise SandboxError(f"cannot pull {image}: {pulled.stderr[-300:]}")

    def hardening_args(self) -> list[str]:
        lim = self.limits
        return [
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(lim.pids),
            "--cpus", str(lim.cpus),
            "--memory", lim.memory,
            "--memory-swap", lim.memory,
            "--read-only",
            "--tmpfs", f"/tmp:rw,exec,nosuid,size={lim.tmp_size}",
        ]

    # ---------------------------------------------------------------- lifecycle
    def prepare(self, source: Path, image: str) -> str:
        if not source.is_dir():
            raise SandboxError(f"source {source} is not a directory")
        self.ensure_image(image)
        volume = f"nexus-work-{uuid.uuid4().hex[:12]}"
        created = self._run([self._docker, "volume", "create", "--label", "nexus=1", volume],
                            timeout_s=60)
        if not created.ok:
            raise SandboxError(f"volume create failed: {created.stderr[-300:]}")
        args = [
            self._docker, "run", "--rm", "--user", "0:0",
            "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE",
            "--cap-add", "FOWNER", "--security-opt", "no-new-privileges",
            "--network", "none", "--pids-limit", "64",
            "--mount", f"type=bind,src={source.resolve().as_posix()},dst=/src,readonly",
            "--mount", f"type=volume,src={volume},dst=/work",
            image, "sh", "-c",
            # .nexus is NEXUS's own working area (venv, corepack): a repository that ships one
            # must not pre-seed it (e.g. a sitecustomize.py in the venv NEXUS later creates)
            "cp -a /src/. /work/ && rm -rf /work/.git /work/.nexus && mkdir -p /work/.nexus "
            "&& chown -R 10001:10001 /work",
        ]
        result = self._run(args, timeout_s=600)
        if not result.ok:
            self.destroy(volume)
            raise SandboxError(f"prepare failed: {(result.stderr or result.stdout)[-400:]}")
        return volume

    def run_step(self, volume: str, name: str, image: str, script: str, *, network: bool,
                 env: Mapping[str, str] | None = None, timeout_s: int | None = None,
                 mounts: Sequence[tuple[str, str]] = ()) -> StepResult:
        """Run one step. `mounts` are extra (volume, path) pairs, used only for the shared
        dependency cache during install steps; an `env` value of "" unsets a default."""
        container = f"nexus-step-{uuid.uuid4().hex[:12]}"
        timeout = timeout_s or self.limits.timeout_s
        envs: list[str] = []
        base_env = {"HOME": "/tmp", "CI": "1", "npm_config_cache": "/tmp/.npm",
                    "npm_config_update_notifier": "false", "PIP_NO_CACHE_DIR": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "NEXT_TELEMETRY_DISABLED": "1",
                    "COREPACK_HOME": "/work/.nexus/corepack",
                    "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"}
        for key, value in {**base_env, **(env or {})}.items():
            if value != "":
                envs += ["-e", f"{key}={value}"]
        extra: list[str] = []
        for vol, target in mounts:
            extra += ["--mount", f"type=volume,src={vol},dst={target}"]
        args: Sequence[str] = [
            self._docker, "run", "--rm", "--name", container, "--user", SANDBOX_UID,
            *self.hardening_args(),
            "--network", "bridge" if network else "none",
            "--mount", f"type=volume,src={volume},dst=/work", *extra, "-w", "/work",
            *envs, image, "sh", "-c", script,
        ]
        start = time.monotonic()
        result = self._run(list(args), timeout_s=timeout)
        if result.timed_out:
            self._run([self._docker, "kill", container], timeout_s=30)
        return StepResult(name, result.returncode, result.stdout, result.stderr,
                          result.timed_out, time.monotonic() - start, network)

    def ensure_owned_volume(self, volume: str, image: str) -> None:
        """Create a named volume (if missing) writable by the sandbox user."""
        inspect = self._run([self._docker, "volume", "inspect", volume], timeout_s=30)
        if inspect.ok:
            return
        self.ensure_image(image)
        created = self._run([self._docker, "volume", "create", "--label", "nexus=cache",
                             volume], timeout_s=60)
        if not created.ok:
            raise SandboxError(f"volume create failed: {created.stderr[-300:]}")
        chowned = self._run([
            self._docker, "run", "--rm", "--user", "0:0", "--cap-drop", "ALL",
            "--cap-add", "CHOWN", "--security-opt", "no-new-privileges", "--network", "none",
            "--mount", f"type=volume,src={volume},dst=/cache", image,
            "chown", "10001:10001", "/cache"], timeout_s=120)
        if not chowned.ok:
            self.destroy(volume)
            raise SandboxError(f"cache volume setup failed: {chowned.stderr[-300:]}")

    def volume_size_mb(self, volume: str, image: str) -> float | None:
        result = self._run([
            self._docker, "run", "--rm", "--user", SANDBOX_UID, "--network", "none",
            "--cap-drop", "ALL", "--mount", f"type=volume,src={volume},dst=/cache,readonly",
            image, "du", "-sk", "/cache"], timeout_s=300)
        if not result.ok:
            return None
        try:
            return round(int(result.stdout.split()[0]) / 1024, 1)
        except (IndexError, ValueError):
            return None

    def destroy(self, volume: str) -> None:
        self._run([self._docker, "volume", "rm", "-f", volume], timeout_s=120)

    @contextmanager
    def session(self, source: Path, image: str) -> Iterator[SandboxSession]:
        volume = self.prepare(source, image)
        try:
            yield SandboxSession(self, volume)
        finally:
            self.destroy(volume)
