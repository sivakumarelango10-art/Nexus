# NEXUS AI — Motion, Transition & VFX Standard

Owner requirement (2026-12-06): **perfect animation, transitions and VFX, with no UI breaks and no
errors.** This document turns that into rules the Phase 8 build must follow and tests that prove it.
"Perfect" here means: purposeful, consistent, smooth at the frame budget, never blocking input,
never breaking layout, and always recoverable.

## 1. Principles

1. **Motion explains state.** Every animation corresponds to a real event (job started, test failed,
   commit created). No decorative loops that imply work the agent is not doing.
2. **One motion language.** All timings and curves come from the tokens below — no ad-hoc values.
3. **Never block or shift.** Animations use `transform` and `opacity` only (compositor-friendly).
   Nothing animates `width/height/top/left`. Content never jumps (CLS = 0).
4. **Interruptible.** Any transition can be interrupted by a new state without snapping or queuing.
5. **Degrade gracefully.** Quality tiers, reduced-motion, WebGL loss and no-WebGL all have designed paths.

## 2. Motion tokens

| Token | Duration | Curve | Use |
|---|---|---|---|
| `instant` | 80 ms | `cubic-bezier(0.2, 0, 0, 1)` | hover, press feedback |
| `quick` | 160 ms | `cubic-bezier(0.2, 0, 0, 1)` | tooltips, toggles, small reveals |
| `standard` | 280 ms | `cubic-bezier(0.3, 0, 0, 1)` | panels, cards, list reorder |
| `emphasis` | 450 ms | `cubic-bezier(0.05, 0.7, 0.1, 1)` | route transitions, modal entry |
| `cinematic` | 900–1400 ms | spring (stiffness 120, damping 22, mass 1) | camera moves between 3D workstations |
| exit | 0.75 × entry | `cubic-bezier(0.3, 0, 1, 1)` | all exits are faster than entries |

Stagger for lists: 30 ms per item, capped at 8 items (later items appear together).

## 3. Transitions

- **Route changes:** shared-layout transitions (Framer Motion `layoutId` / `AnimatePresence` with
  `mode="popLayout"`); outgoing view fades + 8 px translate, incoming uses `emphasis`. The 3D canvas is
  mounted once in the root layout and never remounted on navigation — the camera flies to the
  workstation for the new route instead.
- **Data updates:** numbers tween (`standard`), rows enter with height reserved in advance (skeleton
  with identical dimensions) so nothing shifts.
- **Loading:** skeletons match final layout exactly; the 3D scene shows a progressive reveal (low-poly
  proxy → full GLB) rather than a blank canvas.
- **Avatar state changes:** animation clips cross-fade over 300–500 ms (`AnimationAction.crossFadeTo`),
  with the camera easing to the relevant workstation.

## 4. VFX catalogue (3D command center)

| Effect | Technique | Tier |
|---|---|---|
| Bloom on emissive screens/holograms | `@react-three/postprocessing` Bloom, selective (luminance threshold) | Medium+ |
| Anti-aliasing | SMAA (post) — MSAA off when post is on | All |
| Tone mapping | ACES Filmic, sRGB output | All |
| Ambient occlusion | N8AO / SSAO at half resolution | High |
| Holographic task panels | custom shader: fresnel + scanline + subtle noise, additive blending | Medium+ |
| Data-stream particles (commits, events) | single `InstancedMesh` / GPU points, ≤ 4k instances | Medium+ |
| Event pulses (test pass/fail, commit) | ring shockwave shader, 600 ms, colour = outcome | All |
| Depth of field | only during cinematic camera moves | High |
| Vignette + film grain | very subtle, static cost | Medium+ |
| Contact shadows | baked for static set; `ContactShadows` for avatar only | All |
| Environment lighting | prefiltered HDRI (≤ 1k) + baked lightmaps for the room | All |

No chromatic aberration or heavy glitch effects on text — legibility first.

## 5. Performance budget (RTX A2000 Laptop, 4 GB VRAM, shared with Ollama)

| Metric | High | Medium | Low |
|---|---|---|---|
| Target frame time | 16.7 ms | 16.7 ms | 33 ms |
| Device pixel ratio | min(DPR, 1.5) | 1.25 | 1.0 |
| Draw calls | ≤ 150 | ≤ 100 | ≤ 60 |
| Triangles | ≤ 600k | ≤ 300k | ≤ 120k |
| Texture VRAM | ≤ 384 MB | ≤ 256 MB | ≤ 128 MB |
| Shadows | 2048 map, PCF soft | 1024 | baked only |

- Assets: Blender → glTF 2.0 (GLB), Draco/Meshopt geometry, KTX2 (Basis) textures, LODs.
- Adaptive quality: drei `PerformanceMonitor` + `AdaptiveDpr` step tiers down after 2 s below budget
  and up after 10 s above it (hysteresis — never flickers between tiers).
- Rendering pauses (`frameloop="demand"`) when the tab is hidden or the scene is idle; the router can
  request "Low" while local inference runs.

## 6. Robustness rules ("no UI breaks and errors")

- Each panel and the 3D canvas has its own React error boundary with a designed fallback.
- `webglcontextlost` → switch to 2D fallback without a reload; `webglcontextrestored` → rebuild
  resources and resume.
- No-WebGL / software-renderer detection → 2D mode with the same information.
- `prefers-reduced-motion: reduce` → camera cuts instead of flights, no particles/parallax, fades ≤ 150 ms.
- All three.js resources are disposed on unmount (checked by the `dispose_check` dev tool and a heap
  soak test).
- WebSocket reconnects with backoff; stale data is shown as stale (timestamp), never as live.
- Strict TypeScript, ESLint with `react-hooks` rules, no `any` in UI state.

## 7. Verification

Enforced by the UI release gates in `TESTING_STRATEGY.md` §3, plus a recorded motion review
(Playwright video at 60 fps for each route transition and each avatar state) attached to the Phase 8
report.
