# Skill and tool utilization (final mission)

Only skills and tools that were actually used are listed as used. Available but unused ones are
listed separately, with the reason. Nothing here was invented.

## Used

| Skill / tool | Purpose | Files | Contribution | Evidence |
|---|---|---|---|---|
| `web-design-guidelines` skill (Vercel Web Interface Guidelines, fetched fresh from its source) | Review of the new UI against an external checklist | `src/app/integrations/page.tsx`, `src/components/scene/Stage.tsx`, `globals.css` | 3 findings fixed: keyboard focus on a station chip now highlights the 3D station (`onFocus`/`onBlur`); an error message now gives the next step; `touch-action: manipulation` on links and buttons | `UI_AUDIT.md` |
| Blender 5.3 (installed locally; run headless from a script, since the Blender MCP add-on server was not running) | Build the rigged avatar | `assets-src/avatar/build_avatar.py`, `public/models/*.glb` | 19-bone rig, 9 clips, PBR materials, LOD0/LOD1; bone axes measured with a probe script before keying the poses | `THREE_D_ASSET_INVENTORY.md`, preview renders |
| Built-in browser (Claude Browser) | Visual checks of the 3D scene, clicks on 3D stations, 2D fallback | dev server on :3100 (own build folder) | Found and fixed: tight framing, occluding pillars, invisible scanner dish, and a real bug (a disposed canvas's forced context loss left the next canvas hidden) | `THREE_D_VISUAL_AUDIT.md` |
| Playwright e2e (`npm run e2e`, isolated fixture API) | Functional, a11y (axe), CLS, WebGL loss, reduced motion, visual regression, new integration tests | `e2e/*.spec.ts` | Release gates | `FUNCTIONAL_TEST_REPORT.md` |
| Playwright on the RTX A2000 (`perf` and `soak` projects) | GPU frame time, draw calls, triangles; 10-minute leak soak | `e2e/perf.spec.ts`, `e2e/soak.spec.ts` | Found the unreachable high tier; measured p95 16.70 ms at high | `PERFORMANCE_REPORT.md` |
| gitleaks, pip-audit, bandit, zizmor, npm audit (already installed or cached locally) | Security gates | whole repository | No real findings; false positives reviewed one by one | `SECURITY_REPORT.md` |
| Project standards `docs/MOTION_VFX_STANDARD.md`, `docs/TESTING_STRATEGY.md` | Rules for motion, VFX, budgets and gates | scene code | Motion only from real activity; budgets asserted in the perf gate | — |

## Available, not used (and why)

| Skill / tool | Reason |
|---|---|
| Blender MCP (`mcp__blender__*`) | Its add-on server was not running (connection refused on :9876); headless Blender gave the same result reproducibly |
| `generate_3d`, `import_asset` (Poly Haven, Sketchfab, Poly Pizza) | Would download third-party assets or spend credits; the mission requires no paid and no unlicensed assets, and downloads need the owner's permission. The avatar is original instead |
| `threejs-devtools` MCP | Needs a bridge in the page; draw calls and triangles are measured instead by the scene itself (`data-calls`, `data-triangles`) in the perf gate |
| `frontend-design`, `high-end-visual-design`, `design-taste-frontend`, `ui-ux-pro-max`, `impeccable` | The dashboard already has a design system (tokens in `globals.css`, motion tokens); new UI follows it. The impeccable design hook ran on every edited UI file and reported no issues |
| Security "hunt-*" skills | Offensive testing skills; not needed for reviewing this own, local application. Security gates are listed in `SECURITY_REPORT.md` |
