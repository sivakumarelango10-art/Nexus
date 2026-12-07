# Accessibility report (final mission)

All results come from automated gates that run in `e2e/gates.spec.ts` against an isolated
fixture API (port 8799) and a separate production build (`.next-e2e`). Run numbers and dates
are in `FUNCTIONAL_TEST_REPORT.md`.

| Requirement | How it is checked | Result |
|---|---|---|
| No serious or critical WCAG violations on any route | axe-core (`@axe-core/playwright`) on all 10 routes, canvas excluded | **0** serious / critical |
| Keyboard access to every view, including the 3D stations | Skip link (`Skip to content`), sidebar links, and the station strip (`nav "Command centre stations"`); e2e drives the strip with Tab + Enter and checks the route changed | Pass |
| The 3D scene is never the only way | Canvas is `aria-hidden`; every station has a real link with the same live detail; without WebGL the 2D map shows the same data (gate 5, `no-webgl` project) | Pass |
| Visible focus | `:focus-visible` ring (2 px accent outline) on all controls; focusing a station link also highlights its 3D station | Pass (manual check in the browser) |
| Reduced motion | `prefers-reduced-motion: reduce` emulated on 3 routes; no animation longer than 150 ms; the stage reports `data-reduced-motion="true"`; the avatar holds its pose, moves between stations without walking and cross-fades in 150 ms | Pass (gate 6) |
| Live updates are announced | Agent status uses `aria-live="polite"`; action results use `role="status"`; the TEST-notification warning is `role="alert"` | Code review |
| Destructive or outward actions ask first | Kill switch, missed-cycle recovery and TEST notification all need a second, explicit click; Cancel does nothing (tested) | Pass |
| Small screens | No horizontal overflow at 390×844 and 768×1024 (and 4 desktop sizes); panel headers wrap; the station strip scrolls sideways | Pass (overflow gate) |
| Touch | `touch-action: manipulation` on links and buttons (no double-tap zoom delay) | Code review |
| Colour is not the only signal | Every status pill has a text label (for example "not checked", "fail"); each station link states its live activity in text (for example "2 waiting"), so the 3D colour change is never the only signal. On phones the detail line is hidden to save space; the linked view shows the same data | Code review |

## Known limits

- axe checks only what can be computed automatically. No screen-reader session with NVDA or
  JAWS has been recorded for this release.
- Moderate and minor axe findings are not gated (the gate fails only on serious and critical).
- The 3D canvas itself is decorative for assistive technology by design; all of its
  information is in the DOM next to it.
