# Repository scanning

How NEXUS scans a repository, what the result means, and how to handle false positives.

## 1. Pipeline

`clone (read-only, shallow) → profile → secret scan (in-process) → sandboxed steps (Docker)`

Every step that executes repository code runs in Docker: non-root uid 10001, `--cap-drop ALL`,
`no-new-privileges`, read-only root, pid/cpu/memory limits. Only install steps get network access,
and installs always use `--ignore-scripts`, so no lifecycle script ever runs.

| Category | Steps | Counts toward coverage |
|---|---|---|
| install | `python-tools`, `python-deps`, `node-install`, `prisma-generate` | no (setup) |
| lint | `ruff`, `eslint` | yes |
| typecheck | `tsc` | yes |
| test | `pytest`, `node-test` | yes |
| build | `node-build` (deep scans only) | yes |
| security | `bandit`, `pip-audit`, `npm-audit`, plus the in-process secret scan | yes |

If a required install fails, the checks that depend on it are **skipped**, not passed.

## 2. Live phases

While a scan runs, `repository_scans.summary.phase` shows `cloning`, `installing` or `scanning`
(the job itself is `queued` → `running`). A scan cut off by a stopped worker is marked `failed`
with `interrupted: …` the next time a worker starts; it never counts as a result.

## 3. Results

| Result | Meaning |
|---|---|
| `clean` | every applicable check completed and no confirmed/probable finding remains |
| `findings` | every applicable check completed; confirmed/probable findings exist |
| `partial` | at least one check was skipped or timed out. **Never** shown as clean |
| `empty` | the repository has no commits |
| `failed` | clone or sandbox failure; no result |

Each scan stores `coverage` (completed ÷ applicable analysis checks), `confidence`
(`high` = full coverage with tool checks; `medium` = ≥ 50 % or secrets-only; `low` < 50 %; `none`
for failed/empty), `checks` (applicable/completed/skipped/timed_out/failed_prerequisites) and a
state per category (`passed`, `failed`, `timed_out`, `skipped`, `not_applicable`). A test category
of `failed` means the tests ran and reported failures: that is a finding, not lost coverage.

### Health score

- complete scan: 100 minus capped penalties for confirmed/probable findings;
- partial scan: `min(score, coverage × 100)`, so never 100;
- partial scan below 50 % coverage: **no score** (too little ran to judge);
- failed/empty: no score.

The uncapped value is kept as `summary.raw_health`. `nexus scan --reassess` applied this rule once
to partial scans stored before the model existed.

## 4. Secret findings and evidence

The secret scan reports a location, never the value. Confidence depends on context, and the reason
is stored as `evidence`:

| Situation | Confidence |
|---|---|
| token-shaped value in application source | confirmed |
| same in a test, docs, CI or `.env.example` file | probable |
| private-key header followed by key material in source | confirmed (probable elsewhere) |
| private-key header with no key material (docs, regex tests) | smell |
| database URL with a password for a non-local host | confirmed (probable outside source) |
| database URL pointing at localhost / a compose service | smell |

Context lowers confidence; it never hides a match. Clones in `workspace/` are not excluded from
secret detection.

## 5. False positives and accepted risk

```powershell
uv run nexus findings OWNER/REPO --all                       # ids, evidence
uv run nexus findings OWNER/REPO --triage 159 --as false_positive --reason "regex example in docs"
uv run nexus findings OWNER/REPO --triage 159 --as open      # reopen
```

API: `POST /api/findings/{id}/triage` with `{"status": "false_positive"|"accepted_risk"|"open",
"reason": "…"}` and the `X-Nexus-Token` header.

A dismissal needs a reason (≥ 5 characters), is written to the audit chain, applies to every row of
that finding (same repository + fingerprint), is carried to later scans and is excluded from the
health score. Nothing is deleted. Fixed findings cannot be triaged.

## 6. Slow networks

Dependency downloads use a 600 s fetch timeout with 5 retries (npm, pnpm). When the registry is
still too slow, the install finding is `dependency-install-network` (environment, info) and the
scan is partial: rerun it later rather than treating it as a code defect.

## 7. Running scans

```powershell
uv run nexus scan OWNER/REPO            # one repository, foreground
uv run nexus worker                     # drain queued scan jobs
uv run nexus jobs                       # queue state
uv run nexus stop; uv run nexus resume --reason "scan test done" --confirm  # emergency stop
```
