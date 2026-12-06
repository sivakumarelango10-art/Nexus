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
