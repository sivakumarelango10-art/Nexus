# 3D command centre

The dashboard (`apps/dashboard`, Next.js 16 + React Three Fiber) shows what NEXUS is doing as a
small 3D control room above every page. It is a view of real backend state, never an animation
loop of its own. The motion rules are in [MOTION_VFX_STANDARD](MOTION_VFX_STANDARD.md).

## 1. What you see

Six workstations, each a holographic screen:

| Station | Agent states that go there | Pages that point the camera there |
|---|---|---|
| Core | idle, working, coordinating | Overview, Agents, AI providers |
| Scanner | discovering, scanning | Repositories |
| Repair forge | repairing | Autonomous tasks |
| Merge gate | reviewing | Autonomy & approvals |
| Project lab | creating | Project creator |
| Audit vault | stopped (emergency stop) | Memory, Security & audit, Notifications |

- **The avatar** walks to the station of the agent's *current backend state*. The camera looks at
  the station of the page you're on. They are independent: you can watch the merge gate while
  the agent scans.
- **Pulses:** when a job finishes (succeeded or failed), a ring pulses at its station (scan →
  Scanner, repair → Repair forge, merge → Merge gate, project → Project lab).
- **Data streams** flow toward the active station.
- **The caption** under the stage states both in words ("Repositories · agent at Scanner"), so
  nothing depends on seeing the 3D scene.

## 2. Where the data comes from

The page subscribes to `GET /api/events` (server-sent events) through the dashboard's server-side
proxy. The API pushes the `/api/state` snapshot whenever it changes, checking every 2 s.
Connection states:
- **live:** updates are arriving.
- **stale:** no data for 15 s. Shown as stale, never as live.
- **offline:** reconnects with backoff (1 s, 2 s, 4 s … up to 30 s) and keeps the last state on
  screen.

## 3. Rendering and robustness

| Concern | Behaviour |
|---|---|
| No WebGL / software renderer | A designed 2D version of the same stations, with the same caption |
| WebGL context lost | Switches to 2D at once ("WebGL context lost — recovering") and back to 3D when the context is restored |
| Scene throws | An error boundary keeps the page; the 2D version replaces the scene |
| Slow GPU | Adaptive quality tiers: **low** (DPR 1, no bloom, no particles), **medium** (DPR 1.25, bloom, 600 particles), **high** (DPR 1.5, bloom, 1500 particles, shadows). A tier steps down after 2 s over budget and up only after 10 s under it, so it never flickers. |
| Reduced motion | `prefers-reduced-motion`: the camera cuts instead of flying, data streams and screen scanlines stop; gate 6 checks that no CSS animation runs over 150 ms |
| Layout shift | The stage has a fixed size: CLS 0 |
| Force a mode | `?gl=off` forces 2D, `?gl=force` skips WebGL detection |

**Custom avatar:** put a GLB you are licensed to use at `apps/dashboard/public/models/avatar.glb`,
then run `npm run build`. Clips named `idle`, `scanning`, `repairing`, `merging` and `creating`
are crossfaded by agent state; without a GLB, a procedural avatar is used.

## 4. Verification

The UI release gates run in `npm run e2e` (Playwright, Chromium, against a real API with seeded
data). See [TESTING_AND_QA](TESTING_AND_QA.md).

| Gate | Test |
|---|---|
| Zero console errors, CLS 0, no overflow, on every page | gate 1 + 2 |
| Visual regression of every page (3D canvas and timestamps masked) | gate 3 |
| WebGL context loss → 2D → recovery | gate 4 |
| Works fully without WebGL | gate 5 (`no-webgl` project) |
| Reduced motion | gate 6 |
| p95 frame time within budget | gate 7 (`npm run e2e:perf`; needs the real GPU, not run in CI) |
| Accessibility: zero serious or critical axe violations | gate 8 |
| A failing panel does not take the page down | gate 9 |
| Avatar state equals the backend's job state | gate 10 |
| **Workflow O:** the scene follows a backend event the page did not cause | "live scene follows a backend event…": the API is stopped and resumed by direct calls, and the avatar moves to the Audit vault and back over SSE with zero page navigations |

Since 2026-12-07 the visual gate compares at a colour threshold of 0.05 and allows at most 0.2%
of pixels to differ. At the old settings (0.2 / 1%) the dark theme hid whole new panels.
