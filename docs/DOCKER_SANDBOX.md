# Docker sandbox

Repository code is untrusted input, even in your own repositories. NEXUS never runs it on the host:
every install, linter, test and build runs in a throw-away Docker container. The design rationale is
in [SECURITY_MODEL §5](SECURITY_MODEL.md); the code is `backend/nexus/execution/sandbox.py`.

## 1. Lifecycle of one scan

1. **Clone** (host, read-only GitHub access) into `workspace/repositories/<owner>__<name>`.
   Repositories over `NEXUS_MAX_REPO_SIZE_MB` (500) are skipped.
2. **Prepare** in a short-lived root container. It has only CHOWN, DAC_OVERRIDE and FOWNER, and
   `--network none`. It copies the read-only source mount into a fresh named volume
   (`nexus-work-<id>`), deletes `.git` and any repository-shipped `.nexus/`, and hands the files
   to uid 10001. No repository code runs in this step.
3. **Steps**, each in a new container on that volume:
   - *Install* steps (`node-install`, `python-tools`, `python-deps`, `prisma-generate`, and the
     audit steps) have network access. Node installs use `--ignore-scripts`.
   - Everything that executes repository code (`pytest`, `tsc`, `eslint`, `node-test`,
     `node-build`, `ruff`, `bandit`) runs with `--network none`.
4. **Destroy:** the work volume is removed, even when a step fails or times out.

## 2. Limits on every step

| Control | Value |
|---|---|
| User | uid/gid `10001` (never root) |
| Capabilities | `--cap-drop ALL`, `--security-opt no-new-privileges` |
| Filesystem | read-only root; writable `/work` volume and a `nosuid` tmpfs `/tmp` |
| CPU / memory | `NEXUS_SANDBOX_CPUS` (2) / `NEXUS_SANDBOX_MEMORY` (4g, swap equal) |
| Processes | pids limit |
| Time | `NEXUS_SANDBOX_TIMEOUT_S` (900 s) per step; the container is killed on timeout |
| Host access | no host mounts after prepare, never the Docker socket, no credentials or environment from the host |
| Images | `python:3.12-slim-bookworm`, `node:22-bookworm-slim` (official images, pulled by tag) |

## 3. Shared dependency cache

Installs are the slowest part of a scan, so NEXUS keeps three cache volumes:
`nexus-cache-npm-v1`, `nexus-cache-pnpm-v1` and `nexus-cache-pip-v1`.
- **Mounted only for install steps** at `/cache`. Steps that run repository code never see it.
- **Keyed** by sha256 over the cache version, ecosystem, image and lockfile bytes. Lockfiles are
  `package-lock.json` and `pnpm-lock.yaml`; for pip the key covers the fixed tool list. A changed
  lockfile is a new key. Projects without a lockfile do not use the cache.
- **Integrity:** an integrity error (`EINTEGRITY`, pnpm tarball checks, pip hash mismatch) wipes
  that ecosystem's volume and retries the step once without the cache.
- **Size:** `NEXUS_DEP_CACHE_MAX_MB` (10,240), split evenly per ecosystem. After each cycle, while
  Docker is up, an ecosystem over its share is wiped.
- **Index:** hits, misses and wipes are recorded in `system_state` (`depcache:*`,
  `depcache-stats`).

```powershell
uv run nexus cache status
```
```powershell
uv run nexus cache prune
```
```powershell
uv run nexus cache clear
```
Set `NEXUS_DEP_CACHE=false` to turn it off.

Measured on 2026-12-07 with an npm project:
- first install (miss) 12.1 s;
- same lockfile (hit) 5.4 s;
- changed lockfile: new key (miss), 5.8 s.

## 4. Docker Desktop

The daily cycle checks Docker before running scans. If it is stopped and
`NEXUS_DOCKER_AUTOSTART=true`, NEXUS starts Docker Desktop and waits up to
`NEXUS_DOCKER_START_WAIT_S` (240 s). If Docker still isn't up, scans are postponed (not failed)
and an alert says so ([SCHEDULER_OPERATIONS](SCHEDULER_OPERATIONS.md)). `nexus doctor` shows
whether the engine answers.

## 5. Known limits

- **Network during installs.** `python-deps` runs `pip install .` when the project has a
  `pyproject.toml`, which executes the project's build backend. `prisma-generate` runs the
  Prisma CLI from the installed dependencies. Both run with network access, inside the limits
  of section 2: no secrets, no host mounts, non-root, time-limited. A malicious repository could
  therefore reach the internet from these two steps. Running them offline would need
  dependencies to be pre-fetched (pip wheels, Prisma engines). That is tracked, not done.
- **No seccomp/AppArmor profile beyond Docker's defaults**, and no user-namespace remapping.
  These depend on Docker Desktop's configuration.
- **The Docker daemon is trusted.** A compromised Docker Desktop or image registry is out of scope.
