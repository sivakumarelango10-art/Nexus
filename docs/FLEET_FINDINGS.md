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
