# Performance report (final mission)

Measured on 2026-12-07 23:05 IST to 2026-12-08 00:10 IST on the owner's laptop, with the gate
`e2e/perf.spec.ts` (`npm run e2e:perf`). The test opens the production build (`.next-e2e`)
against the isolated fixture API, so the scene shows a busy agent (scanning, data stream on),
six repositories, two approvals waiting and three alerts.

## Command centre frame time

Chromium is launched with `--use-angle=d3d11 --ignore-gpu-blocklist --force_high_performance_gpu`.
The test logs the GPU string it got, so a result can never silently come from the wrong GPU.

| Run | GPU (as reported by WebGL) | Tier | Frames in 8 s | p95 | p99 | Max | Draw calls | Triangles | Result |
|---|---|---|---|---|---|---|---|---|---|
| A | Intel UHD Graphics (integrated) | medium | 481 | 16.80 ms | — | — | 93 | 58,663 | pass |
| B | NVIDIA RTX A2000 Laptop GPU | medium (before the tier fix) | 481 | 16.70 ms | — | — | 93 | 58,663 | pass |
| C | NVIDIA RTX A2000 Laptop GPU | **high** (before the warm-up) | 426 | 16.80 ms | 16.80 ms | 933 ms (1 frame) | 113 | 105,679 | pass |
| D | NVIDIA RTX A2000 Laptop GPU | **high** (before the warm-up) | 428 | 16.70 ms | 16.80 ms | 900 ms (1 frame) | 113 | 105,679 | pass |
| E | NVIDIA RTX A2000 Laptop GPU | **high**, measured after the tier change | 481 | **16.70 ms** | **16.80 ms** | **16.8 ms** | 113 | 105,679 | pass |
| F, G | NVIDIA RTX A2000 Laptop GPU | **high**, with the shader warm-up | 481 | 16.70 ms | 16.80 ms | 16.8 ms (switch frame 133 ms, measured separately) | 113 | 105,679 | pass |

The display runs at 60 Hz with vsync, so 16.7 ms is the floor: the scene renders every frame
on time. Budgets (MOTION_VFX_STANDARD §5): p95 ≤ 16.7 ms (+10 % measurement tolerance) on
high and medium, ≤ 33.4 ms on low; draw calls ≤ 150 / 100 / 60 and triangles ≤ 600k / 300k /
120k for high / medium / low. All runs are inside budget.

## Defect found and fixed: the high tier could never be reached

The adaptive quality monitor stepped up only when frames averaged under 70 % of the budget
(11.7 ms). Frame time is measured with `requestAnimationFrame`, which vsync caps at 16.7 ms
on a 60 Hz screen, so this never happened. Even the A2000 stayed on medium (run B): no
real-time shadows, fewer particles, lower resolution.

Fix (`src/lib/quality.ts`): step up after 10 s **holding** the budget (the rule drei's
`PerformanceMonitor` uses). A tier entered this way that then fails is never tried again in
the session, so tiers cannot oscillate. A stall in the starting tier (shader compilation,
model loading) does not set that ceiling. Five unit tests cover the rule
(`tests/logic.test.ts`, 26 tests pass).

## The pause when the scene steps up to high: from ~0.9 s to ~0.13 s

Runs C and D include one frame of about 0.9 s; run E, measured after the tier change, had
none. The pause came when real-time shadows switched on, about 10 s after load, once per
session. It was traced (2026-12-08, 00:00–00:10 IST) by listing the shader programs before and
after the switch on the A2000:

| Cause | Programs compiled at the switch | Fix (`Scene.tsx`) |
|---|---|---|
| Every material needs a shadow-receiving variant | 10 | `ShaderWarmup` compiles them in the background with `renderer.compileAsync` (parallel shader compile) before the tier is allowed to change |
| Warmed shaders did not match: the scene draws into the post-processing buffer, not the screen | (all of the above) | warm-up compiles into a render target |
| Warmed shaders did not match: three.js replaces `PCFSoftShadowMap` with `PCFShadowMap` at the first shadow render | (all of the above) | the canvas asks for `PCFShadowMap` directly |
| The shadow pass's own depth shaders (plain, skinned, instanced; per side), without fog | 4 | compiled through stand-in objects that share the real geometry |
| The first frame's shadow pass still sees 0 shadow lights (three renders shadows before it updates lights) | 2 | that variant is compiled too |
| The particle stream was rebuilt for the new particle count, which released and recompiled its shader | 1 | allocated once at the largest size; only the draw range changes |

Result, measured by the perf gate (two runs): **0 shader programs compiled at the switch
(51 → 51); worst frame across the switch 133 ms**, down from about 900 ms. The steady state
is unchanged: p95 16.70 ms, max 16.8 ms. Holding the resolution constant did not change the
133 ms, so it is not the buffer resize. It is the Direct3D driver finishing each new shader
on its first real draw, which `compileAsync` cannot reach; removing it would mean drawing each
variant once in advance, spread over many frames. Not done.

The perf gate now fails if the switch compiles any shader or takes 250 ms or more
(`e2e/perf.spec.ts`).

## Long session: no leaks (UI-19)

`e2e/soak.spec.ts` (`npm run e2e:soak`, project `soak`, RTX A2000, `--expose-gc`) cycles
through the six station views with client-side navigation for 10 minutes, so the same 3D
canvas lives the whole time while the SSE stream keeps updating it. Run on 2026-12-07 at
about 23:25–23:36 IST: 39 laps, 234 station visits.

| Measure (after garbage collection) | Start | After 10 min |
|---|---|---|
| JS heap | 23.1 MB | 23.1 MB |
| Live geometries | 79 | 79 |
| Live textures | 31 | 31 |
| Shader programs | 41 | 41 |
| DOM nodes | 152 | 152 |

Samples every 8 laps were identical too. The gate allows small noise (heap +25 % + 5 MB,
geometries +5, textures +2, programs +2); none was used.

## Other budgets

| Item | Value | Budget / note |
|---|---|---|
| Avatar GLB, high and medium | 2.14 MB, 42.5k triangles | loaded once, cached |
| Avatar GLB, low tier | 0.51 MB, 6.0k triangles | LOD1 from the same Blender script |
| Textures | none (parameter-based PBR materials) | ~0 texture VRAM |
| Layout shift (CLS) | 0 on all 10 routes | gate 1 + 2 |
| Background tab | no frames rendered while the tab is hidden | `frameloop="never"` on `visibilitychange` (`Scene.tsx`) |
