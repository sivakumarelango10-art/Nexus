# UI audit (final mission)

Design system: "premium dark futuristic enterprise control centre". Tokens live in
`apps/dashboard/src/app/globals.css` (colours, radius, motion tokens from MOTION_VFX_STANDARD).
New UI in this mission reuses those tokens. No new font or colour family was added.

## Routes and controls

Every route reads real API data through the read-only proxy (`/api/*`, path allowlist). Every
action goes through a same-origin `/control/*` route that adds the API token server-side.

| Route | Data | Controls (all wired to a real API) |
|---|---|---|
| `/` Overview | `/api/state` (SSE), jobs, repairs | Emergency stop / resume (header, every route) |
| `/repositories` | repositories, scans, findings | filter, select, finding triage |
| `/tasks` | jobs, repairs | job cancel |
| `/agents` | agents, goals, goal detail (tasks, messages) | start goal, cancel goal (with reason) |
| `/memory` | memory list, search, stats | add instruction, correct, forget |
| `/autonomy` | policy, approvals, history | global mode, per-repo policy, kill switch, approve / reject |
| `/projects` | ideas | — (read-only list) |
| `/integrations` (new; `/providers` redirects) | integrations, AI status | test GitHub, test AI, live platform checks, send TEST notification (asks first) |
| `/security` | audit verify, findings | — |
| `/notifications` | notifications, deliveries, cycles | acknowledge, acknowledge all, missed-cycle recovery (asks first) |

Static scan: all 37 `<button>`s have handlers (multi-line tags checked one by one); no
`href="#"`, no TODO / "coming soon" / mock / lorem text in `src/`.

## 3D scene is never the only way

The canvas is `aria-hidden`. The station strip (`nav "Command centre stations"`) gives a link
to every view a station opens, with the same live detail, and works by keyboard. Focusing a link
also highlights its 3D station. The sidebar links to every route. With no WebGL, a software
renderer, context loss or a scene error, the 2D map shows the same information.

## Review against the Web Interface Guidelines (fetched fresh, 2026-12-07)

Files: `integrations/page.tsx`, `scene/Stage.tsx`, the new CSS.

| Finding | Fix |
|---|---|
| Keyboard focus on a station chip did not highlight the 3D station (hover only) | `onFocus` / `onBlur` set the highlight |
| An error message gave no next step | Now names `uv run nexus notify check` |
| No `touch-action: manipulation` on controls | Added for `a, button` |
| Loading state of `/integrations` had a different layout from the loaded page (layout shift) | All panels always render with fixed-height bodies; refreshes keep the last good data (`useApi`) |
| (found by the new 390×844 gate) The `/notifications` panel header pushed "Send test alert" 127 px past the screen edge | Panel headers and action groups wrap on narrow screens |
| (found at 390×844) The connection label overlapped "Agent: idle" in the top bar | Tighter top bar below 480 px; measured: label ends at 100 px, connection starts at 160 px |
| (found by the CLS gate) The AI providers notes moved down 40 px when the slow provider table replaced its skeleton (CLS 0.0012) | The panel body is swapped in one step once both data sources have arrived |
| Platform checks the doctor had not probed (Docker) showed a green "ok" | Shown as "not checked" on Integrations; only a live check can turn them green |
| Copy uses sentence case, not Title Case | Kept: the whole product uses sentence case consistently |

Passing: visible `:focus-visible` ring, explicit transition properties, `…` and curly quotes,
live `role="status"` regions, real links for navigation, `minmax(0, 1fr)` truncation, tabular
numbers, dark `color-scheme` and theme colour, styled native `select`.

## Responsive

Automated overflow gate (no horizontal scroll on any route) at 1920×1080, 1440×900, 1280×720,
1024×768, 768×1024 and 390×844 (`e2e/gates.spec.ts`). Results: `FUNCTIONAL_TEST_REPORT.md`.

## Agent experience

`/agents`: role cards from the real role registry, goals with their real task chain and
messages, start and cancel (token-protected, audited; the emergency stop halts all work).
Per-goal **pause / resume / reassign do not exist in the backend**, so the UI does not show
them (no fake controls). The global pause is the emergency stop. Status: DEFERRED.

## Skills & Capabilities view

NEXUS has no runtime skill registry. Its real capability registry is the agent role list,
already shown on `/agents`. A "skills" page would show invented cards, so none was built.
Developer tooling used to build NEXUS is listed in `SKILL_UTILIZATION.md`, not in the product.
