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

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nexus.execution.process import CancelHook, ProcessResult, run
from nexus.github.auth import SUBPROCESS_BLOCKED_GITHUB_ENV_VARS, strip_github_credential_env

log = logging.getLogger(__name__)

SANDBOX_UID = "10001:10001"
PYTHON_IMAGE = "python:3.12-slim-bookworm"
NODE_IMAGE = "node:22-bookworm-slim"
JAVA_IMAGE = "maven:3.9-eclipse-temurin-21"
_BLOCKED_SANDBOX_ENV = SUBPROCESS_BLOCKED_GITHUB_ENV_VARS


def _sandbox_host_env() -> dict[str, str]:
    """Host environment for ``docker`` CLI calls with GitHub and askpass secrets stripped."""
    return strip_github_credential_env(os.environ)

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
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled

    def summary(self) -> dict[str, object]:
        out: dict[str, object] = {
            "name": self.name, "exit_code": self.exit_code, "timed_out": self.timed_out,
            "duration_s": round(self.duration_s, 1), "network": self.network,
        }
        if self.cancelled:
            out["cancelled"] = True
        return out


@dataclass
class SandboxSession:
    sandbox: DockerSandbox
    volume: str
    steps: list[StepResult] = field(default_factory=list)
    cancel_event: threading.Event | None = None
    should_cancel: CancelHook | None = None

    def step(self, name: str, image: str, script: str, *, network: bool,
             env: Mapping[str, str] | None = None, timeout_s: int | None = None,
             mounts: Sequence[tuple[str, str]] = (),
             cancel_event: threading.Event | None = None,
             should_cancel: CancelHook | None = None) -> StepResult:
        result = self.sandbox.run_step(
            self.volume, name, image, script, network=network,
            env=env, timeout_s=timeout_s, mounts=mounts,
            cancel_event=cancel_event or self.cancel_event,
            should_cancel=should_cancel or self.should_cancel,
        )
        self.steps.append(result)
        return result


class DockerSandbox:
    def __init__(self, limits: SandboxLimits | None = None, runner: Runner = run,
                 docker: str = "docker") -> None:
        self.limits = limits or SandboxLimits()
        self._run = runner
        self._docker = docker
        self._lock = threading.Lock()
        self._active_containers: set[str] = set()

    def active_containers(self) -> set[str]:
        with self._lock:
            return set(self._active_containers)

    def _is_cancelled(self, cancel_event: threading.Event | None,
                      should_cancel: CancelHook | None) -> bool:
        return bool((cancel_event is not None and cancel_event.is_set())
                    or (should_cancel is not None and should_cancel()))

    def _run_docker(
        self,
        args: list[str],
        *,
        timeout_s: float,
        cancel_event: threading.Event | None = None,
        should_cancel: CancelHook | None = None,
    ) -> ProcessResult:
        """Invoke a Docker CLI subprocess with a sanitized host environment."""
        run_kwargs: dict[str, Any] = {"timeout_s": timeout_s, "env": _sandbox_host_env()}
        if cancel_event is not None:
            run_kwargs["cancel_event"] = cancel_event
        if should_cancel is not None:
            run_kwargs["should_cancel"] = should_cancel
        return self._run(args, **run_kwargs)

    def _run_container(self, container: str, args: list[str], *, timeout_s: float,
                       cancel_event: threading.Event | None = None,
                       should_cancel: CancelHook | None = None) -> ProcessResult:
        with self._lock:
            self._active_containers.add(container)
        try:
            result = self._run_docker(
                args, timeout_s=timeout_s, cancel_event=cancel_event, should_cancel=should_cancel
            )
        except BaseException:
            self._force_cleanup_container(container, remove=True)
            raise
        finally:
            with self._lock:
                self._active_containers.discard(container)

        cancelled = bool(getattr(result, "cancelled", False) or result.returncode == 130)
        if result.timed_out or cancelled:
            self._force_cleanup_container(container, remove=cancelled)
        return result

    def _force_cleanup_container(self, container: str, *, remove: bool) -> None:
        kill_res = self._run_docker([self._docker, "kill", container], timeout_s=30)
        if remove or not kill_res.ok:
            self._run_docker([self._docker, "rm", "-f", container], timeout_s=30)

    # ------------------------------------------------------------------ helpers
    def available(self) -> bool:
        return self._run_docker([self._docker, "info", "--format", "{{.ServerVersion}}"],
                                timeout_s=20).ok

    def image_present(self, image: str) -> bool:
        return self._run_docker([self._docker, "image", "inspect", image], timeout_s=20).ok

    def ensure_image(self, image: str) -> None:
        if not self.image_present(image):
            pulled = self._run_docker([self._docker, "pull", image], timeout_s=900)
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
    def prepare(self, source: Path, image: str, *,
                cancel_event: threading.Event | None = None,
                should_cancel: CancelHook | None = None) -> str:
        if not source.is_dir():
            raise SandboxError(f"source {source} is not a directory")
        if self._is_cancelled(cancel_event, should_cancel):
            raise SandboxError("cancelled before sandbox prepare")
        self.ensure_image(image)
        volume = f"nexus-work-{uuid.uuid4().hex[:12]}"
        created = self._run_docker(
            [self._docker, "volume", "create", "--label", "nexus=1", volume], timeout_s=60
        )
        if not created.ok:
            raise SandboxError(f"volume create failed: {created.stderr[-300:]}")
        container = f"nexus-prepare-{uuid.uuid4().hex[:12]}"
        args = [
            self._docker, "run", "--rm", "--name", container,
            "--label", "nexus=1", "--label", "nexus.kind=prepare",
            "--label", f"nexus.volume={volume}", "--user", "0:0",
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
        try:
            result = self._run_container(container, args, timeout_s=600,
                                         cancel_event=cancel_event, should_cancel=should_cancel)
        except BaseException:
            self.destroy(volume)
            raise
        if not result.ok:
            self.destroy(volume)
            if getattr(result, "cancelled", False) or result.returncode == 130:
                raise SandboxError("prepare cancelled")
            raise SandboxError(f"prepare failed: {(result.stderr or result.stdout)[-400:]}")
        return volume

    def run_step(self, volume: str, name: str, image: str, script: str, *, network: bool,
                 env: Mapping[str, str] | None = None, timeout_s: int | None = None,
                 mounts: Sequence[tuple[str, str]] = (),
                 cancel_event: threading.Event | None = None,
                 should_cancel: CancelHook | None = None) -> StepResult:
        """Run one step. `mounts` are extra (volume, path) pairs, used only for the shared
        dependency cache during install steps; an `env` value of "" unsets a default."""
        if self._is_cancelled(cancel_event, should_cancel):
            return StepResult(name, -1, "", "cancelled before step", False, 0.0, network,
                              cancelled=True)
        container = f"nexus-step-{uuid.uuid4().hex[:12]}"
        timeout = timeout_s or self.limits.timeout_s
        envs: list[str] = []
        base_env = {"HOME": "/tmp", "CI": "1", "npm_config_cache": "/tmp/.npm",
                    "npm_config_update_notifier": "false", "PIP_NO_CACHE_DIR": "1",
                    "PYTHONDONTWRITEBYTECODE": "1", "NEXT_TELEMETRY_DISABLED": "1",
                    "COREPACK_HOME": "/work/.nexus/corepack",
                    "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"}
        for key, value in {**base_env, **(env or {})}.items():
            if key.upper() in _BLOCKED_SANDBOX_ENV:
                continue
            if value != "":
                envs += ["-e", f"{key}={value}"]
        extra: list[str] = []
        for vol, target in mounts:
            extra += ["--mount", f"type=volume,src={vol},dst={target}"]
        args: Sequence[str] = [
            self._docker, "run", "--rm", "--name", container,
            "--label", "nexus=1", "--label", "nexus.kind=step",
            "--label", f"nexus.volume={volume}", "--user", SANDBOX_UID,
            *self.hardening_args(),
            "--network", "bridge" if network else "none",
            "--mount", f"type=volume,src={volume},dst=/work", *extra, "-w", "/work",
            *envs, image, "sh", "-c", script,
        ]
        start = time.monotonic()
        result = self._run_container(
            container, list(args), timeout_s=timeout,
            cancel_event=cancel_event, should_cancel=should_cancel)
        cancelled = bool(getattr(result, "cancelled", False) or result.returncode == 130)
        return StepResult(name, result.returncode, result.stdout, result.stderr,
                          result.timed_out, time.monotonic() - start, network, cancelled=cancelled)

    def ensure_owned_volume(self, volume: str, image: str) -> None:
        """Create a named volume (if missing) writable by the sandbox user."""
        inspect = self._run_docker([self._docker, "volume", "inspect", volume], timeout_s=30)
        if inspect.ok:
            return
        self.ensure_image(image)
        created = self._run_docker(
            [self._docker, "volume", "create", "--label", "nexus=cache", volume], timeout_s=60
        )
        if not created.ok:
            raise SandboxError(f"volume create failed: {created.stderr[-300:]}")
        chowned = self._run_docker([
            self._docker, "run", "--rm", "--user", "0:0", "--cap-drop", "ALL",
            "--cap-add", "CHOWN", "--security-opt", "no-new-privileges", "--network", "none",
            "--mount", f"type=volume,src={volume},dst=/cache", image,
            "chown", "10001:10001", "/cache"], timeout_s=120)
        if not chowned.ok:
            self.destroy(volume)
            raise SandboxError(f"cache volume setup failed: {chowned.stderr[-300:]}")

    def volume_size_mb(self, volume: str, image: str) -> float | None:
        result = self._run_docker([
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
        self._run_docker([self._docker, "volume", "rm", "-f", volume], timeout_s=120)

    def cleanup_orphans(self, *, protected_containers: set[str] | None = None,
                        protected_volumes: set[str] | None = None,
                        include_running: bool = False) -> dict[str, list[str]]:
        """Safely remove orphaned NEXUS sandbox containers and work volumes without touching
        dependency cache volumes (`nexus=cache`) or active containers/volumes."""
        skip_c = (protected_containers or set()) | self.active_containers()
        skip_v = protected_volumes or set()
        seen: dict[str, tuple[str, str]] = {}
        for filt in ("label=nexus=1", "name=nexus-step-", "name=nexus-prepare-"):
            res = self._run_docker([self._docker, "ps", "-a", "--filter", filt,
                                    "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}"], timeout_s=30)
            if not res.ok:
                continue
            for line in res.stdout.splitlines():
                parts = line.split("\t", 2)
                if len(parts) < 3:
                    continue
                cid, cname, status = parts[0].strip(), parts[1].strip(), parts[2].strip()
                if cid and (cname.startswith("nexus-step-") or cname.startswith("nexus-prepare-")):
                    seen[cid] = (cname, status)
        removed_containers: list[str] = []
        for cid, (cname, status) in seen.items():
            if cid in skip_c or cname in skip_c:
                continue
            if not include_running and status.lower().startswith("up"):
                continue
            if self._run_docker([self._docker, "rm", "-f", cid], timeout_s=30).ok:
                removed_containers.append(cname or cid)

        removed_volumes: list[str] = []
        vol_res = self._run_docker([self._docker, "volume", "ls", "--filter", "label=nexus=1",
                                    "--format", "{{.Name}}"], timeout_s=30)
        if vol_res.ok:
            for line in vol_res.stdout.splitlines():
                vol = line.strip()
                if not vol.startswith("nexus-work-") or vol in skip_v:
                    continue
                # Non-forced remove first so any container still attached prevents deletion;
                # containers belonging to dead jobs were already cleared above.
                if self._run_docker([self._docker, "volume", "rm", vol], timeout_s=30).ok:
                    removed_volumes.append(vol)
        return {"containers": removed_containers, "volumes": removed_volumes}

    @contextmanager
    def session(self, source: Path, image: str, *,
                cancel_event: threading.Event | None = None,
                should_cancel: CancelHook | None = None) -> Iterator[SandboxSession]:
        volume = self.prepare(source, image, cancel_event=cancel_event, should_cancel=should_cancel)
        try:
            yield SandboxSession(self, volume, cancel_event=cancel_event,
                                 should_cancel=should_cancel)
        finally:
            self.destroy(volume)
