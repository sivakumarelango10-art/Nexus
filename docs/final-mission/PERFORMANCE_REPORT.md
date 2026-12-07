# Performance report (final mission)

Measured on 2026-12-07 between 23:05 and 23:25 IST on the owner's laptop, with the gate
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
| C | NVIDIA RTX A2000 Laptop GPU | **high** | 426 | 16.80 ms | 16.80 ms | 933 ms (1 frame) | 113 | 105,679 | pass |
| D | NVIDIA RTX A2000 Laptop GPU | **high** | 428 | 16.70 ms | 16.80 ms | 900 ms (1 frame) | 113 | 105,679 | pass |
| E | NVIDIA RTX A2000 Laptop GPU | **high**, measured after the tier change | 481 | **16.70 ms** | **16.80 ms** | **16.8 ms** | 113 | 105,679 | pass |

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

## Known limit: one pause when the scene steps up to high

Runs C and D include one frame of about 0.9 s. Run E waited until after the tier change and
had none (max 16.8 ms). The pause is the one-time shader recompilation when real-time shadows
switch on, about 10 s after the page loads, once per session. It is not repeated: the tier
does not step down again on this GPU. Removing it would mean compiling the shadow shaders in
advance (for example with `renderer.compileAsync` on a hidden copy of the scene); that is
listed as a follow-up, not done.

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
