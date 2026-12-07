# Fleet findings: Qraftly, Theervu AI, Storeside (2026-12-07)

The owner's real repositories with open findings after the last complete scans. Everything
below was established read-only (stored scan records, the GitHub contents API, a read-only
clone in the sandbox). **No repository was modified.** The repair proposals are diffs for the
owner to apply, or for NEXUS to apply only after an explicit approval.

| Repository | Finding (scan record) | Verdict | Action |
|---|---|---|---|
| qraftly | #1518 `postgres-url-with-password` `.env.example:7`, probable/high | **False positive** (scanner) | Scanner fixed in `52abd6f`; optional repo hardening |
| theervu-ai | #1607 `prisma-version-mismatch` `package.json`, probable/high | **Real, low impact** (unused dependency) | Proposal A or B below |
| storeside | #1605, #1606 `parse-error` `apps/api/vitest*.config.ts`, confirmed/high | **Real, misclassified**: a lint-scope gap, not broken code | Scanner fixed in `0b3663c`; repo proposal below |
| storeside | #1604 `test-failure` (root test) | **Scanner artifact** (stale scan, before `b456510`) | Rescan #92 queued; nothing to change in the repo |

## Qraftly: `.env.example:7`

Evidence:
- The line is `DATABASE_URL=postgresql://neondb_owner:<password>@ep-cool-forest-123456.us-east-2.aws.neon.tech/neondb?sslmode=require`.
- The password is Neon's `npg_` prefix followed by a placeholder word. The host
  `ep-cool-forest-123456` is Neon's documentation example name, not a real endpoint.
- The value appears nowhere else in the repository.
- The file is `.env.example`, which is committed on purpose as a template.

Why it was reported: the secret scanner's placeholder list did not account for a vendor prefix,
so `npg_<placeholder>` was not recognised as a placeholder.

Fix in NEXUS (`52abd6f`): the placeholder check strips known vendor prefixes (`npg_`) first.
A unit test covers it. The rescan queued for the 02:00 cycle (job #91) should close the finding.

Optional hardening in the repository, a proposal only: make the placeholder unmistakable for
every scanner, not only NEXUS.

```diff
-DATABASE_URL=postgresql://neondb_owner:npg_…@ep-cool-forest-123456.us-east-2.aws.neon.tech/neondb?sslmode=require
+DATABASE_URL=postgresql://<user>:<password>@<endpoint>.neon.tech/neondb?sslmode=require
```

## Theervu AI: Prisma CLI 8 vs client 7

Evidence (`package.json`, lockfile, tree):
- `"@prisma/client": "^7.10.0"` (dependencies, line 16) and `"prisma": "8.0.0-rc.13"`
  (devDependencies, line 46). The lockfile resolves both.
- `prisma/schema.prisma` declares **0 models**.
- No source file imports `@prisma/client`.
- The real schema lives in `supabase/migrations/*.sql`, and the app talks to Supabase.

Impact: Prisma 8 has no `prisma generate`; it uses `prisma contract emit`. So the 7.x client is
never generated. That breaks nothing today only because nothing uses it. It becomes a real
failure as soon as someone imports the client, and a release-candidate CLI sits in the
toolchain.

**Proposal A (recommended): remove the unused Prisma configuration.**

```diff
 // package.json
-    "@prisma/client": "^7.10.0",
 …
-    "prisma": "8.0.0-rc.13",
```

Then delete `prisma/schema.prisma` and any `prisma` scripts or `postinstall` hook, and
regenerate the lockfile with the repo's package manager.

**Proposal B (if Prisma is planned): pin the CLI to the client's major version.**

```diff
-    "prisma": "8.0.0-rc.13",
+    "prisma": "^7.10.0",
```

Neither proposal was installed or built in the sandbox. Verification is: install, then
`build`, then `test`, which NEXUS's repair pipeline runs before any PR.

## Storeside: ESLint parse errors in `apps/api/vitest*.config.ts`

Evidence:
- `apps/api/eslint.config.mjs:13` sets `parserOptions.project: 'tsconfig.json'`, which turns on
  typed linting with only that tsconfig.
- `apps/api/tsconfig.json` does not include `vitest.config.ts` or `vitest.pg.config.ts`.
- `apps/api/tsconfig.vitest.json` does include them (`"include": ["vitest.config.ts", "vitest.pg.config.ts"]`).
- The project's own lint script is `eslint "{src,test}/**/*.ts"`, so it never lints those
  files. NEXUS lints the whole package (`eslint .`), so it reaches them, and typescript-eslint
  then reports "file was not found in any of the provided project(s)".

Verdict: a gap in lint scope, not broken code. The files compile under `tsconfig.vitest.json`.

Fix in NEXUS (`0b3663c`): this parse error is now a low/probable `outside-tsconfig` lint
finding instead of high/confirmed.

**Repository proposal:** let the typed linter see both projects.

```diff
 // apps/api/eslint.config.mjs
-        project: 'tsconfig.json',
+        project: ['tsconfig.json', 'tsconfig.vitest.json'],
         tsconfigRootDir: import.meta.dirname,
```

Also remove `apps/api/.eslintrc.cjs`, a legacy config that flat-config ESLint ignores and that
misleads readers.

## Storeside: root `test-failure`

The stored scan ran `pnpm --filter @storeside/api test` before `prisma-generate:apps/api`, so
the generated Prisma client was missing. The setup ordering was fixed in NEXUS `b456510`, after
this scan. The finding is a scanner artifact. Rescan job #92 confirms or refutes this. If the
test still fails after setup runs first, it is a real finding and is reported as such.

## Status after this report

- The fixes in NEXUS are committed and pushed; CI is green for `52abd6f`.
- The rescans of all 34 stale or unverified repositories (including #91 qraftly and #92
  storeside) are queued for the scheduled 02:00 cycle. Their results are recorded in
  `docs/IMPLEMENTATION_TRACKER.md` once the cycle's records exist, not before.
- No proposal has been applied to any real repository. Each one needs the owner's approval.

_The section above is kept as written on 2026-12-07 morning. What happened next is below._

## Fleet rescan, 2026-12-07 (results)

The 02:00 slot was skipped (laptop on battery). The catch-up cycle #1 ran at 03:04 UTC while
Docker Desktop was down, so most of its scans, including #91 and #92, were stored as failed
(that defect is fixed: such scans are now postponed). The 27 affected repositories were queued
again as jobs #98–#124 and run by a worker started at 03:58 UTC. Every job ran once: no retry,
no cancellation. Times
are UTC; "Findings" counts confirmed and probable findings by severity (critical / high /
medium); lint smells are not counted. One private repository is counted but not named.

| Job | Repository | Scan | Commit | Result | Coverage | Confidence | Health | Findings c/h/m | Done |
|---|---|---|---|---|---|---|---|---|---|
| 98 | AgentHQ | #104 | `2317d34` | findings | 100 % | high | 7 | 1 / 1 / 59 | 04:02 |
| 99 | AgentSINC | #105 | `2c7387a` | findings | 100 % | high | 71 | 1 / 1 / 4 | 04:07 |
| 100 | E-invitation | #106 | `fba9839` | clean | 100 % | high | 100 | 0 / 0 / 0 | 04:08 |
| 101 | Elanxzz-Assistant | #107 | `cf2092d` | findings | 100 % | high | 0 | 2 / 10 / 5 | 04:09 |
| 102 | FixMyCity | #108 | `bf2c804` | findings | 100 % | high | 0 | 1 / 14 / 2 | 04:15 |
| 103 | FixMyCity2 | #109 | `f5bc969` | findings | 100 % | high | 20 | 2 / 8 / 1 | 04:22 |
| 104 | (private repository) | #110 | — | findings | 100 % | high | 36 | 2 / 5 / 2 | 04:30 |
| 105 | KalviLearn | #111 | `a5ada20` | **partial** | 67 % | medium | 50 | 0 / 8 / 1 | 04:50 |
| 106 | MaamAI | #112 | `3f21f6a` | findings | 100 % | high | 0 | 0 / 7 / 74 | 04:58 |
| 107 | Nexus (this repository) | #113 | `eae7559` | findings | 100 % | high | 40 | 2 / 5 / 0 | 05:07 |
| 108 | Redbloom | #114 | `87948e9` | clean | 100 % | medium | 100 | 0 / 0 / 0 | 05:08 |
| 109 | SkillBridge | #115 | `96b64f5` | findings | 100 % | high | 54 | 0 / 7 / 2 | 05:13 |
| 110 | StoreFlow | #116 | `40069a9` | findings | 100 % | high | 30 | 0 / 32 / 152 | 05:23 |
| 111 | Syllora | #117 | `71f94dc` | findings | 100 % | high | 80 | 0 / 2 / 4 | 05:40 |
| 112 | TODO_List | #118 | `e475f6c` | clean | 100 % | high | 100 | 0 / 0 / 0 | 05:41 |
| 113 | Typing-Agent | #119 | `b819b71` | **partial** | 75 % | medium | 75 | 0 / 0 / 0 | 05:59 |
| 114 | alphaacademy | #120 | `46ddf09` | findings | 100 % | high | 92 | 0 / 1 / 1 | 06:01 |
| 115 | calculator | #121 | `57d43f2` | clean | 100 % | medium | 100 | 0 / 0 / 0 | 06:01 |
| 116 | guhas | #122 | `8eb78b6` | findings | 100 % | high | 67 | 1 / 3 / 0 | 06:04 |
| 117 | hydrotwin | #123 | `569137d` | findings | 100 % | high | 88 | 0 / 1 / 0 | 06:08 |
| 118 | jessie | #124 | `0ee0e6d` | clean | 100 % | high | 100 | 0 / 0 / 0 | 06:08 |
| 119 | test fixture | #125 | `d2bea17` | clean | 100 % | high | 100 | 0 / 0 / 0 | 06:11 |
| 120 | qraftly | #126 | `89b7237` | clean | 100 % | high | 100 | 0 / 0 / 0 | 06:15 |
| 121 | sincommunity | #127 | `a4ca0ec` | clean | 100 % | high | 100 | 0 / 0 / 0 | 06:16 |
| 122 | smart-travel | #128 | `6e2ab2c` | clean | 100 % | high | 100 | 0 / 0 / 0 | 06:18 |
| 123 | storeside | #129 | `cea8421` | findings | 100 % | high | 98 | 0 / 0 / 0 | 06:26 |
| 124 | teamsinc | #130 | `4a8064e` | findings | 100 % | high | 94 | 0 / 1 / 0 | 06:27 |

The worker exited by itself at 06:27 UTC: 27 jobs succeeded, 0 failed, 0 retried (25 complete
scans, 2 partial). No scan job is left queued.

Fleet state afterwards (`nexus fleet`, 06:35 UTC): 43 repositories, **38 fresh**, 2 partial
(KalviLearn 67 %, Typing-Agent 75 %), 2 empty (no commits), 1 outdated (NEXUS itself, which
received new commits after its scan).

Job #94 (the test fixture's scan in cycle #1) is the one stored while Docker was down
(result `failed`); job #119 rescanned it clean. The two `partial` scans name the checks they
could not finish on the Repositories page; they are never reported as clean.

Where a repository has critical findings, this public page gives only counts. The rules, files
and evidence are in the local dashboard (Repositories → the repository), not here, so this page
never points anyone at a credential that may still be live. Those repositories are the owner's
to fix; NEXUS has not modified any of them.

### Qraftly: false positive closed

Scan #126 ran on the **same commit** (`89b7237`) as scan #59, which reported #1518
`postgres-url-with-password` in `.env.example:7`. #126 no longer reports it (the finding is now
`fixed`), so the scanner fix `52abd6f` is what closed it, not a change in the repository. The
other 75 results are low-severity lint smells, which do not count against health.

### Storeside: both verdicts confirmed

Scan #129 ran on the **same commit** (`cea8421`) as scan #63, with all 8 checks completed:

- #1604 root `test-failure`: no longer reported, and the test check **passed**. It was the
  scanner's setup ordering (fixed in `b456510`), as concluded above, not a defect in the
  repository.
- #1605, #1606 `parse-error` in `apps/api/vitest*.config.ts`: now reported as #3104 and #3105,
  `outside-tsconfig`, low/probable, as intended by `0b3663c`. The lint-scope gap is real, so
  the repository proposal above still applies.
- 8 `postgres-url-with-password` results in CI, docs and test files are at `smell` confidence:
  the scanner's evidence for each is "local development database (127.0.0.1 or localhost)".
  They are shown but not counted; health 98.

### Theervu AI

Not rescanned: its scan #64 (2026-12-06, 100 % coverage) was still fresh. Finding #1607
(Prisma CLI 8 vs client 7) stands, with proposals A and B above.

### NEXUS's own findings (scan #113): false positives

All 9 high or critical results are synthetic test fixtures or the security audit quoting one:
the synthetic AWS-style test key (`tests/unit/test_memory.py:114`, `docs/SECURITY_AUDIT.md:58`),
PostgreSQL URLs with made-up passwords in tests of the secret scanner itself
(`test_memory.py`, `test_finding_triage.py`, `test_phase2_scanning.py`) and a truncated PEM
block in `test_redaction.py`. The same items were reviewed in
[SECURITY_AUDIT](SECURITY_AUDIT.md). They are left `open` for the owner to triage as false
positives (`uv run nexus findings Nexus --triage ID --as false_positive --reason "test fixture"`);
NEXUS does not triage on its own.

## Afternoon verification, 2026-12-07

Read from the live database and GitHub (read-only). No repository other than NEXUS was changed.

**Fleet state:** 43 repositories: 38 fresh, 2 partial, 2 empty, 1 NEXUS (see below).
0 failed, 0 inaccessible, 0 excluded.

**Partial scans: the exact checks that did not complete**

| Repository | Scan | Coverage | Check not completed | Reason class | What did complete |
|---|---|---|---|---|---|
| KalviLearn | #111 | 67 % | `node-test` timed out at the 900 s step limit | timeout. `npm test` runs `scripts/test-evaluation-pipeline.ts`, which drives the app's code-execution pipeline over Python/JS/C++/Java submissions in the network-less sandbox; where it stalls was not determined | install, Prisma generate, `tsc`, `npm audit`, secret scan |
| Typing-Agent | #119 | 75 % | `python-deps` timed out at 900 s, so `pytest` was skipped as its prerequisite | missing dependencies: PaddlePaddle, PaddleOCR, OpenCV and PySide6 are very large wheels | ruff, bandit, pip-audit, secret scan |

These are justified limitations, not scanner errors. Raising the 900 s limit would slow every
cycle for two repositories; that is the owner's call.

**Empty repositories:** both have no commits. GitHub answers HTTP 409 "Git Repository is empty"
on `/commits` (checked 2026-12-07). They are public and accessible: genuinely empty, not
misclassified.

**Known findings, re-checked:** Qraftly #1518 `fixed`; Storeside #1604, #1605, #1606 `fixed`,
with #3104/#3105 open at low/probable; Theervu AI #1607 open. The scan copy still has no source
file importing `@prisma/client`, no script calling Prisma, and a schema with 0 models.
**Recommendation (proposal only): A**, remove both Prisma packages. Theervu AI was not touched.

### NEXUS self-scan #131 (commit `63c7a2d`): a scanner defect, fixed

The scan finished `partial` (71 %, health 34). Investigating it found a NEXUS scanner defect
(D-08 in [FINAL_MISSION_PROGRESS](FINAL_MISSION_PROGRESS.md)):

- `python-tools` (installs ruff, bandit, pip-audit and pytest) timed out at its 300 s limit.
  It had taken 50 s in scan #113. The other network step was slow too (`python-deps` 266 s
  against 51 s) while Docker and its other containers were starting, so the slow part was the
  link or the machine's load, not the new dependency cache (named Docker volumes, first use,
  a miss).
- ruff and bandit were correctly skipped. **pytest still ran**, printed
  "No module named pytest", and became a **high `test-failure` finding (#3118) against
  NEXUS**: an environment failure blamed on the repository.

Fix (`scanners.py`, `scan_service.py`):
- the test step also needs the tools step (`needs=`), so it is skipped when the tools step fails;
- a step may declare output that means its own tool is missing; that step is logged as
  "scanner tool unavailable", is never parsed into findings, and does not count as covered;
- the tools install limit goes from 300 s to 600 s.

Tests: `test_failed_tool_install_skips_the_test_run_instead_of_blaming_the_repository` and
`test_missing_test_runner_is_recorded_as_not_run_not_as_a_failing_suite`. Both fail on the old
code. #3118 stays in scan #131's history: findings are not overwritten.

**The 9 high/critical secret-pattern results**, inspected one by one in scan #131 (same
locations as #113). No values are reproduced here:

| Finding (#131) | Location | Context | Classification |
|---|---|---|---|
| #3108 | `docs/SECURITY_AUDIT.md:58` | the audit quoting the synthetic AWS-style test key | documentation of a fixture; the literal was removed from the doc this afternoon |
| #3109 | `tests/unit/test_finding_triage.py:46` | `test_database_urls_local_vs_remote`, host `localhost` | test value for the local-URL rule |
| #3110 | `tests/unit/test_memory.py:113` | `test_paraphrases_are_folded_by_embedding`, host `db.internal` | fixture proving memory refuses secrets |
| #3111 | `tests/unit/test_memory.py:114` | same test, synthetic AWS-style key | fixture (already reviewed in `.gitleaksignore`) |
| #3112 | `tests/unit/test_memory.py:130` | `test_placeholder_passwords_are_not_secrets`, host `prod` | test value |
| #3113 | `tests/unit/test_phase2_scanning.py:268` | `test_secret_scan_skips_documentation_database_urls`, host `db.internal` | test value written into a temporary file |
| #3114, #3115 | `tests/unit/test_phase2_scanning.py:501–502` | `test_vendor_prefixed_placeholder_passwords_are_placeholders`, hosts `ep-x.neon.tech` and `prod` | test values (the test asserts they are *not* placeholders) |
| #3116 | `tests/unit/test_redaction.py:28` | `test_private_key_block`, a PEM whose body is just `MIIE...` | truncated fixture, no key material |

None is a real credential. They must stay detectable: these tests prove that the secret
scanner and redaction catch exactly such strings. All are left `open` for the owner to triage
(`uv run nexus findings Nexus --triage ID --as false_positive --reason "<why>"`), as before.

### NEXUS self-scan #132 (commit `9915363`, the fixed scanner)

Rescanned 15:41–15:46 IST after the fix was pushed: **succeeded, 100 % coverage, high
confidence**, 8 of 8 checks completed. pytest passed inside the sandbox, ruff and bandit ran,
and tsc, ESLint, node tests and npm audit passed. The false finding #3118 is now `fixed`, and
the SECURITY_AUDIT quote is no longer reported. The 8 remaining high/critical results are the
test fixtures in the table above (#3109–#3116 by location), still `open` for the owner.

It was also the **first live use of the shared dependency cache**:

| Step | Scan #131 (cache miss) | Scan #132 (cache hit) |
|---|---|---|
| `python-tools` | timed out at 300 s | 50.9 s |
| `node-install:apps/dashboard` | 409.6 s | 44.8 s |

`nexus cache status`: pip 1 key / 1 hit, npm 1 key / 1 hit; 2 misses, 2 hits in all.

The fleet still listed NEXUS as `outdated` after #132, because the inventory held the commit
from the last discovery (2026-12-06). Another small defect (D-09), fixed in the commit after
`9915363`: a completed scan now records the head it cloned as the repository's latest commit,
and discovery reporting a newer commit still makes it outdated
(`test_scan_of_a_newer_head_than_the_inventory_is_fresh_not_outdated`). NEXUS itself will show
`outdated` again after every new commit until the nightly cycle rescans it. That is correct.

## Evening check, 2026-12-07 17:00 IST

Read from the live database (`nexus fleet`), not from the counts above: **43 repositories,
fresh 38, partial 2, empty 2, outdated 1.** The outdated one is NEXUS itself, behind by today's
own commits. Its rescan after this evening's commit is recorded below. The new private
`mindvault-cli` (approval #3) is not in the inventory yet: discovery runs in the nightly cycle.

### The two partial scans: can they be improved safely?

| Repository | What is missing | Safe improvement available? |
|---|---|---|
| KalviLearn (#111, 67 %) | `node-test` hit the 900 s limit with no output | **No change in NEXUS.** `npm test` is `npx tsx scripts/test-evaluation-pipeline.ts` (551 lines), which submits Python, JavaScript, C++ and Java programs to the app's own code-execution path. Scan steps that run repository code have no network, by design. A longer limit would only make the cycle wait longer for a suite that needs services the sandbox does not give it. The step stays `timed_out`, and the coverage stays 67 % |
| Typing-Agent (#119, 75 %) | `python-deps` hit 900 s, so `pytest` was skipped as its prerequisite | **No, not without weakening a safety rule.** The requirements are PySide6, OpenCV, NumPy, Pillow and more. The shared dependency cache deliberately excludes repository `pip` installs: a `requirements.txt` can name another package index or a local or VCS source, and building a source package runs its code, so one repository could poison what another installs. NEXUS's own scanner-tool install is the only cached `pip` step. The skipped test step is reported as skipped, not as a failing suite (D-08) |

Neither is counted as full coverage, and neither definition was changed.

### NEXUS findings #3109–#3116: commands for the owner

Inspected again at 17:00 IST: every location is unchanged since scan #132 (last change to these
files: `0b3663c`), and each line is a fixture in a test of the secret detector or redaction.
They were **not** triaged automatically.

**Before triaging, know its scope.** A triage decision is stored per *fingerprint*, and a
fingerprint is tool + rule + file + message. The message of a secret-pattern finding never
includes the value, so the decision covers every hit of that rule in that file, now and later:
#3110 and #3112 share one fingerprint, and #3113, #3114 and #3115 share another. Marking them
false positive would also hide a real credential added to the same test file later. For these
test files that is a small risk, but it is a real one. It is recorded as open defect D-14 in
FINAL_MISSION_PROGRESS. Five commands cover all eight findings, if you agree:

```powershell
uv run nexus findings Nexus --triage 3109 --as false_positive --reason "test fixture: localhost database URL for the local-vs-remote URL rule (tests/unit/test_finding_triage.py)"
```
```powershell
uv run nexus findings Nexus --triage 3110 --as false_positive --reason "test fixtures (#3110, #3112): database URLs proving the memory store refuses secrets and placeholder passwords (tests/unit/test_memory.py)"
```
```powershell
uv run nexus findings Nexus --triage 3111 --as false_positive --reason "test fixture: synthetic AWS-style key, already reviewed in .gitleaksignore (tests/unit/test_memory.py)"
```
```powershell
uv run nexus findings Nexus --triage 3113 --as false_positive --reason "test fixtures (#3113-#3115): database URLs for the documentation-URL and vendor-placeholder rules (tests/unit/test_phase2_scanning.py)"
```
```powershell
uv run nexus findings Nexus --triage 3116 --as false_positive --reason "test fixture: truncated PEM block with no key material (tests/unit/test_redaction.py)"
```

Each command records the reason in the audit log. Nothing is deleted, and `--as open` undoes it.

> **Superseded at 19:30 IST.** D-14 is fixed (per-value fingerprints for secret findings, see
> FINAL_MISSION_PROGRESS). The five commands above are no longer needed: after the fix, scan
> #134 reported the same 8 locations as #3173–#3180, and each was triaged separately as a
> verified test fixture (1 row each). A real secret added to one of these files later gets its own
> fingerprint and stays open.

### NEXUS self-scan #133 (commit `7cb86d2`, after the evening pass)

11:47–11:54 UTC: **succeeded, 100 % coverage, high confidence, 8 of 8 checks** (ruff, bandit,
pytest, npm audit, tsc, ESLint, node tests, secret scan), no skipped or timed-out step. The
scanned head equals `main`, and the fleet lists NEXUS `fresh`. The 8 high/critical results are
the same test fixtures, as new rows #3146–#3153 with the same fingerprints as #3109–#3116, so
the commands above apply to them too (a triage decision is stored per fingerprint). The new
test files added no findings. Fleet after the scan: fresh 39, partial 2, empty 2.

### Theervu AI #1607: recommendation re-checked

Re-checked on NEXUS's local scan copy (commit `2d2b833`, read-only; the repository itself was
not touched): "prisma" appears only in `package.json`, the lockfile, `prisma/schema.prisma` and
`.env.example` (plus an unrelated vendored skill document). No script uses it, and no source file
imports `@prisma/client` or `PrismaClient`. 38 source files use Supabase. **Recommendation
unchanged: Proposal A**, remove both Prisma packages and the empty schema. Proposal B only if
Prisma is planned. #1607 stays an open proposal: changing that repository needs your approval.

## Final pass, 2026-12-07 evening

### Typing-Agent (#119, 75 %): measured, not assumed

The mission asked whether a repository-specific, isolated `pip` cache would let the test step
run. A per-repository volume would be safe: only that repository's own installs would read
it, so it could poison only itself. Before writing that code it was measured in a throwaway
container with the scan's hardening (non-root, all capabilities dropped, 2 CPUs, 4 GB) and the
repository's own `answer_agent/requirements.txt`:

| Run | Result | Time |
|---|---|---|
| cold, empty cache | **failed**: `Failed building wheel for evdev` | 824 s (the scan's limit is 900 s) |
| warm, 373 MB cache | **failed**: the same `evdev` build error | 21 s |
| wheels only (`--only-binary=:all:`) | no wheel for `pyautogui` | 6 s |

Root cause: `pynput` requires `evdev` on Linux. `evdev` ships only as source and needs a C
compiler and kernel headers, which the slim sandbox image does not have. The repository is a
Windows desktop app (PySide6, `pyautogui`, `pynput`, `start_agent.bat`), and its tests import
the capture and typing modules that load these packages. A cache only turns a 15-minute timeout
into a 21-second failure; the tests still cannot run. So **no cache was added**: it would add
code and disk use without changing coverage. The step stays reported as it is, and coverage
stays 75 %.

What would give real coverage is a change in Typing-Agent itself, which is the owner's call
and is not needed for any defect. Two options: platform markers (`pynput; sys_platform ==
"win32"`) together with tests that don't import the desktop modules, or a Windows CI job.
The scratch measurement volume was removed.

### Theervu AI #1607: fixed through a pull request (owner-authorized)

[theervu-ai#1](https://github.com/sivakumarelango10-art/theervu-ai/pull/1) removes
`@prisma/client`, `prisma` and the empty schema. The lockfile was regenerated as a strict
subset: 350 packages removed, none added, no integrity change. Verified in the sandbox on `main`
and on the branch: install, `tsc`, vitest 181/181 and `next build` (with network, for Google
Fonts) all pass. GitHub checks: Vercel preview, GitGuardian, Vercel Preview Comments all pass;
`main` is unprotected. Squash-merged as `7173934`; production deployment succeeded and
https://theervu-ai.vercel.app answers 200. NEXUS scan #135 of `7173934`: succeeded, coverage
100 %, health 100, **#1607 `fixed`**.

### KalviLearn (#111, 67 %): the "hang" was a test runner that never exited

Reproduced in the sandbox (no network, 420 s limit): **all 29 pipeline tests passed**, then the
process stayed alive until killed (`rc=124`). The process list showed the warm Pyodide worker
that `sandboxHost` forks: its IPC channel keeps Node's event loop running. Fix in
[KalviLearn#57](https://github.com/sivakumarelango10-art/KalviLearn/pull/57): the test script
calls the existing `resetWorkerForTesting()` when it finishes, so `npm test` exits (`rc=0`,
24 s). The server's worker lifecycle is unchanged. `tsc` clean; GitHub checks (Vercel preview,
GitGuardian) passed; `main` unprotected. Squash-merged as `c18cc00`; production deployment
succeeded, https://kalvilearn.vercel.app answers 200. KalviLearn's coverage changes only after
NEXUS rescans it (the next cycle that sees the new head).

**Verified 2026-12-07 22:05 IST:** NEXUS scan #136 of KalviLearn `c18cc00`: **succeeded,
coverage 100 %** (was #111: partial, 67 %). `node-test` passed in 25.0 s (was: timed out at
900 s). Health 50 → 56; the remaining findings are its own and unchanged. Fleet now: **40
fresh, 1 partial (Typing-Agent, explained above), 2 empty.**
