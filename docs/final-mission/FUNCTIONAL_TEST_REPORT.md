# Functional test report (final mission)

All automated runs use isolated data: pytest uses temporary databases; the dashboard e2e
suite starts its own fixture API (`nexus.devtools.e2e_server`, port 8799, temporary database,
fake read-only GitHub transport) and its own production build (`.next-e2e`, port 3100). No
test touched the owner's database, sent a real notification, or stopped the owner's API
(:8765) or dashboard (:3000).

## Results (2026-12-07, final working tree)

| Suite | Command | Result |
|---|---|---|
| Python lint | `uv run ruff check backend tests` | pass |
| Python types | `uv run pyright` (Windows) and `--pythonplatform Linux` | 0 errors on both |
| Python tests | `uv run pytest` | **474 passed**, 5 deselected (opt-in `live` / `docker`) |
| Dashboard lint | `npm run lint` (`--max-warnings 0`) | pass |
| Dashboard types | `npm run typecheck` | pass |
| Dashboard unit | `npm test` (vitest) | **26 passed** |
| Dashboard e2e | `npm run e2e:build` + `playwright --project=chromium --project=no-webgl` | **52 passed** (see the final run below) |
| 3D performance | `npm run e2e:perf` on the RTX A2000 | pass (`PERFORMANCE_REPORT.md`) |
| Long session (leaks) | `npm run e2e:soak` on the RTX A2000, 10 min | pass: heap, geometries, textures, programs and DOM nodes unchanged |
| CI | GitHub Actions on `971db53` | backend and dashboard jobs green |

## What the 52 e2e tests cover

| Area | Tests |
|---|---|
| Every route: zero console errors, zero layout shift (CLS 0) | 10 (one per route) |
| No horizontal overflow at 1920×1080, 1440×900, 1280×720, 1024×768, 768×1024, 390×844 | 6 |
| Visual regression (3D canvas and clocks masked) | 10 routes |
| WebGL context loss → 2D fallback → recovery; no WebGL at all; reduced motion; accessibility (axe) | 4 |
| A failing panel does not take down the page | 1 |
| Avatar state = backend job state; live scene follows a backend event it did not cause (SSE); platform health shows the backend's real diagnostics | 3 |
| Emergency stop round trip; kill switch with confirmation | 2 |
| Notification centre (badge, delivery status, acknowledge); missed-run recovery (one request only) | 2 |
| Scan coverage (complete vs partial); finding triage; autonomy approvals; repository policy; agents (start, cancel); memory (search, add, correct, forget) | 6 |
| Cross-origin refusal and input validation: notifications, triage, autonomy, agents, memory | 5 |
| Integrations: a real test call, its receipt, Cancel sends nothing; same-origin, allowlist, token | 2 |
| Station strip opens the same views as the 3D stations, by keyboard | 1 |

## Defects the gates found in this mission (all fixed)

| Gate | Defect | Fix |
|---|---|---|
| Route `/integrations` 404 | API proxy allowlist lacked `integrations` | added to the allowlist regex |
| CLS on `/integrations` (0.0018, then 0.0012) | panels changed height while loading; then the AI notes moved when the provider table arrived | fixed-height panel bodies; AI body swapped in one step |
| Overflow at 390×844 | `/notifications` header button 127 px off screen; top-bar text overlap | wrapping headers; tighter top bar under 480 px |
| Perf on the A2000 | the high tier was unreachable (vsync-capped frame time) | step up after holding budget; ceiling after a failed trial |
| Perf on the A2000 | stepping up to high froze the scene for ~0.9 s (shaders compiled on the spot) | shader warm-up before the switch; now 0 shaders compiled, ~0.13 s; gated |
| Visual review | unprobed Docker check shown as "ok"; vault view blocked by the core; "not checked" pill truncated | "not checked" status; off-axis vault camera; wider status column |

## Live checks on the owner's machine

Recorded in `OPERATIONAL_EVIDENCE.md` (the 02:00 IST scheduled cycle of 2026-12-08 and the
controlled restart).

## Final run

On the final build (2026-12-07, about 23:20 IST): 52 passed in 2.6 min, with the integrations
snapshot regenerated from that build and reviewed; then the soak passed (10.7 min).
