# NEXUS 2.0 — UI Bug Register (Baseline Audit)

> **Baseline:** `origin/main` at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53` (2026-12-21)  
> **Audit method:** Static full-code audit of `apps/dashboard/` (all 11 routes, 7 write proxies, read proxy, CSS, Vitest, Playwright, CI) plus prior Playwright snapshot metadata (`test-results/.last-run.json`).  
> **Live browser audit status:** **Pending Chrome remote debugging** — attempting `chrome_devtools` against `http://127.0.0.1:3000` returned `Could not find DevToolsActivePort for chrome at C:\Users\sivak\AppData\Local\Google\Chrome\User Data\DevToolsActivePort` (`ENOENT`). Screenshots and live console/network captures will be attached once remote debugging is enabled or Playwright runs are enabled in M3.

---

## Status (2026-12-22)

| ID | Status |
| --- | --- |
| UI-001 | Fixed earlier (route and unit test in place) |
| UI-002, UI-003, UI-004, UI-006, UI-007, UI-008, UI-009 | **Fixed**; regression tests in `e2e/ui.spec.ts` and `tests/errors-and-live.test.ts` |
| UI-005 | **Partly fixed**: test wording and screenshots match the pages. Still open: a Playwright and axe job in GitHub Actions |
| UI-010 | **Mostly fixed**: ARIA, reason hint, phone menu, quiet screen-reader status, `.pill-branch_pushed`, one accent colour, "Command centre". Still open: merging the repeated `@media` blocks |
| UI-011 | **Open**: `/api/fleet`, job cancel and discovery buttons; screenshots for Linux |

Also found and fixed in the same pass: waiting approvals and an active emergency stop were missing
from "Needs attention"; the last station chip touched the edge of the 3D stage; class labels were
cut in the repository table; phones showed sideways-scrolling tables, a hidden-scroll navigation
and list rows cut to a few letters; Security showed an empty write scope as nothing at all.

The table below is the original audit, kept as it was written.

---

## Severity Legend

- **P0:** Blocks core safety/operation or corrupts state.
- **P1:** Broken user control, invisible error on critical action, severely clipped primary UI, or failing test/drift.
- **P2:** State loss, confusing UX, layout clipping, missing loading/error states, or accessibility gap.
- **P3:** Minor copy, token consistency, or unwired backend endpoint.

---

## Registered Issues

| ID | Sev | Area / File | Defect & Reproduction Steps | Planned Fix / Regression Test | Target |
| --- | --- | --- | --- | --- | --- |
| **UI-001** | **P1** | `/autonomy` proxy — `src/app/control/autonomy/route.ts:7` vs `src/app/autonomy/page.tsx:18,82,257` | **Bug:** `OPS` allowlist omits `"branch_push"`. Selecting any non-`"inherit"` value for `branch_push` in Global or Repo Policy editor and clicking Save sends HTTP 400. | Add `"branch_push"` to `OPS` Set; add route unit test + Playwright round-trip test. | M3 |
| **UI-002** | **P1** | `/agents` — `src/app/agents/page.tsx:130-138` & `src/app/globals.css:218-220` | **Layout clipping:** `<details>` message payload is rendered inside `<li className="row">` (4-column grid, fixed `height: 40px`, `white-space: nowrap; overflow: hidden`). Message summaries crush into `92px` and expanded JSON clips at `40px`. | Use a dedicated `.agent-msg-row` block layout with auto height and wrapping `<pre>`; verify via Playwright overflow/bounding-box test. | M3 |
| **UI-003** | **P1** | Global shell & `/integrations` — `src/components/Shell.tsx:174`, `src/app/integrations/page.tsx:39`, `src/app/globals.css:131` | **Invisible error feedback:** `.control-error` is visually clipped to `1px × 1px` (`position: absolute; clip: rect(0 0 0 0)`). Emergency Stop/Resume errors and integration test failures are hidden from sighted users. | Render a visible inline alert banner (`role="alert"`) while keeping screen-reader announcement; add Playwright error-injection test. | M3 |
| **UI-004** | **P1** | Silent errors — `notifications/page.tsx:261-271`, `memory/page.tsx:170`, `page.tsx:100`, `agents/page.tsx:36`, `memory/page.tsx:81`, `src/lib/api.ts:23,55,66`, all 7 `/control/*` routes | **Swallowed/misreported errors:** Delivery channels show `"off"`/`"none"` on API error; Memory Stats shows `<Skeleton />` forever on error; Overview Portfolio lacks loading/error/empty states; repo selects ignore fetch failures; `control()`, `integrationTest()`, and `triageFinding()` drop backend error JSON; `/control/*` misreports non-JSON 500s as `502 backend unreachable`. | Add explicit error/empty states, parse JSON error bodies uniformly (safe fallback for non-JSON upstream errors), and add unit/Playwright mocked-500 tests. | M3 |
| **UI-005** | **P1** | E2E drift & CI gap — `e2e/gates.spec.ts:154` vs `src/app/page.tsx:55`; `test-results/.last-run.json`; `.github/workflows/ci.yml` | **Test drift & failing snapshot:** `gates.spec.ts:154` expects `"All {n} checks ok."` while `page.tsx:55` renders `"All {n} checks passed."`. Latest recorded run failed `visual /autonomy` (12,722 px / 1% diff). Playwright/axe suites do not run in GitHub Actions CI. | Align assertion, investigate and refresh `/autonomy` baseline after live check, and add headless Playwright + axe smoke job to CI. | M3 |
| **UI-006** | **P2** | Forms losing state — `repositories/page.tsx:61-71`, `autonomy/page.tsx:349,403,332,266` | `TriageForm` calls `setOpen(false)` in `finally` (wipes reason on error); `GlobalForm`/`PolicyEditor` remount via `key={JSON.stringify(...)}` on SSE refresh (wipes unsaved edits); repo filter is case-sensitive; `PolicyEditor` omits `max_files`, `max_lines`, `max_prs_per_day`, and `note`. | Close only on success; stabilize form keys and track dirty state; lowercase filter; expose remaining limit fields. | M3 |
| **UI-007** | **P2** | Double-submit & refresh bugs — `agents/page.tsx:100`, `memory/page.tsx:22,86,151`, `integrations/page.tsx:92`, `tasks/page.tsx:24` | Missing `busy` disable guards on cancel/memory/test buttons; `tasks/page.tsx` keys refetch only on `repairs[0].id` (misses in-place status/PR changes); search clear `×` does not reset `submitted`. | Add `busy` state, include status hash in refresh key, and clear `submitted` on empty search. | M3 / M10 |
| **UI-008** | **P2** | Minor row clipping — `page.tsx:50`, `autonomy/page.tsx:442`, `tasks/page.tsx:46,59` | `.health-hint` clips inside 40px `.row`; `.history-row` clips 4th child reason onto second row; repair row renders 3 children in 4-col grid (blank 112px slot); empty `risk_reasons` shows trailing `"Risk: {tier} — "`. | Add flexible row modifiers and omit empty dash. | M3 |
| **UI-009** | **P2** | SPA nav & SSE staleness — `page.tsx:30`, `src/lib/live.ts:72-76`, URL selection state | `<a href="/notifications">` triggers full reload unmounting persistent 3D `<Stage>`; `staleTimer` checks `readyState !== OPEN` so hung-open SSE never transitions to `"stale"`; selected items in `/repositories`, `/tasks`, `/agents`, `/autonomy` are not URL-synced. | Use `<Link>`, trigger `"stale"` based on `lastMessageAt`, and sync `?selected=` query params. | M3 / M10 |
| **UI-010** | **P2/P3** | A11y & CSS hygiene — `autonomy/page.tsx:377`, `repositories/page.tsx:120`, `tasks/page.tsx:48`, `globals.css:49,91-94,364-555`, `Shell.tsx:151` | `aria-selected` on `<tr>`; missing `aria-pressed` on active repair row; disabled reason-gated buttons lack helper text; duplicate `@media` blocks & `overflow-x: hidden`; hidden `.nav-badge[data-empty]` reserves mobile width; rotating `.agent-target` inside `aria-live="polite"`; missing `.pill-branch_pushed`; legacy teal vs `--accent`; `"Command Center"` vs `"Command centre"`. | Clean up ARIA semantics, inline validation hint, CSS consolidation, `.pill-branch_pushed`, and token/copy consistency. | M10 |
| **UI-011** | **P3** | Unwired backend & CI font drift — `api/app.py:477,526,763`, `projects/page.tsx`, `e2e/gates.spec.ts-snapshots/` | `/api/fleet`, `POST /api/jobs/{id}/cancel`, and `POST /api/discovery/runs` are not wired into dashboard proxies/UI; `/projects` is read-only; system-font snapshots are `-win32.png` only (drift on Linux CI). | Proxy/expose needed controls where real actions exist; stabilize font stack or configure Linux snapshot baselines for CI. | M10 |

---

## Live Screenshot Evidence Log

| Date | Route | Viewport | Status | Evidence |
| --- | --- | --- | --- | --- |
| 2026-12-21 | All 10 routes (`http://127.0.0.1:3000`) | `1440×900`, `390×844` | Blocked (tool prerequisite) | `chrome_devtools` could not connect: `DevToolsActivePort` missing (`ENOENT`). Re-run once Chrome remote debugging is enabled. |
| Prior run | `/autonomy` (Playwright) | `1440×900` | Failed snapshot (recorded on disk) | `apps/dashboard/test-results/.last-run.json` — `visual /autonomy` (`12,722 px` / 1% diff). |
