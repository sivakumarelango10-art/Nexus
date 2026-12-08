# Acceptance matrix (final mission)

Two separate scores, as the mission requires. The UI checks are **not** merged into the
operational denominator.

## Operational acceptance: 48 / 49

The full table with evidence for all 49 criteria is the canonical
[`docs/ACCEPTANCE_MATRIX.md`](../ACCEPTANCE_MATRIX.md). This mission changed no verified
criterion. Closed during the mission: 23. Open: 24.

| # | Criterion | Status | What closes it |
|---|---|---|---|
| 23 | An on-time 02:00 run | ✅ real | task fired 2026-12-08 02:00:01 IST, result 0; cycle #2 scheduled, slot 2026-12-08, one row, succeeded 02:07:54; 8/8 jobs; audit OK (`docs/operations/CYCLE_2026-12-08_REPORT.md`) |
| 24 | Reboot / sign-out survival | ❌ failed (1 check), fix applied | controlled restart 2026-12-08 02:18 done; recovery checks all pass; sign-in health check 0xC000013A after a console `close` event. Cause confirmed (Windows Terminal window); hidden launcher `run_hidden.vbs` applied to the health-check task and verified on demand (result 0). Needs one real sign-in (or restart) with result 0 (`docs/operations/REAL_REBOOT_VERIFICATION.md`, restart 2) |

Criterion 30 (email and Telegram) stays ✅ real, with one security caveat: the Gmail app
password must be rotated by the owner and the channel re-tested (`SECURITY_REPORT.md`).

## UI acceptance: 22 of 23 pass, 1 partial

| ID | Requirement | Status | Evidence |
|---|---|---|---|
| UI-01 | Every dashboard route loads and works | ✅ | e2e: 10 routes, zero console errors (`FUNCTIONAL_TEST_REPORT.md`) |
| UI-02 | Every interactive control has a real action | ✅ | static scan of all buttons; each control has an e2e round trip (`UI_AUDIT.md`) |
| UI-03 | Every frontend API action works | ✅ tested | e2e against the fixture API, including cross-origin refusal and validation for every control route |
| UI-04 | Every supported integration has a complete usable UI | 🟡 partial | status, real tests, receipts and history for AI, GitHub, notifications and platform. **Configuration is in the terminal, not the browser**, by decision (secrets never pass through page JavaScript; `INTEGRATION_MATRIX.md`) |
| UI-05 | Every registered NEXUS skill is represented accurately | ✅ | NEXUS has no runtime skill registry; its capability registry (agent roles) is shown on `/agents`. No invented skills page (`UI_AUDIT.md`, `SKILL_UTILIZATION.md`) |
| UI-06 | Every agent has accurate live state | ✅ | `/agents` from the real role registry; e2e "agents: live roles…" |
| UI-07 | Complete 3D environment | ✅ | six stations, room, fleet wall, lighting (`THREE_D_VISUAL_AUDIT.md`, `evidence/`) |
| UI-08 | High-quality articulated avatar and animations | ✅ | Blender-built rig, 19 bones, 9 clips, PBR, LOD (`THREE_D_ASSET_INVENTORY.md`). Stylised android, static fingers |
| UI-09 | Stations interactive and data-driven | ✅ | hover, click and keyboard; glow and alerts from `stationActivity` |
| UI-10 | Live SSE behaviour | ✅ | e2e "live scene follows a backend event it did not cause" |
| UI-11 | Camera and transitions | ✅ | per-station camera flights (screenshots); vault framing fixed |
| UI-12 | WebGL fallback and restoration | ✅ | e2e gates 4 and 5 |
| UI-13 | Responsive UI | ✅ | 6 viewports from 1920×1080 to 390×844 |
| UI-14 | Accessibility | ✅ automated | axe: 0 serious / critical on all routes; keyboard path to every station (`ACCESSIBILITY_REPORT.md`). No screen-reader session recorded |
| UI-15 | No console errors or unhandled exceptions | ✅ | every e2e test fails on any console error |
| UI-16 | No horizontal overflow | ✅ | overflow gate at 6 sizes (found and fixed two at 390 px) |
| UI-17 | No layout shift | ✅ | CLS 0 on all 10 routes (found and fixed on `/integrations`) |
| UI-18 | 3D performance meets the measured target | ✅ | RTX A2000, high tier: p95 16.70 ms, 113 draw calls (`PERFORMANCE_REPORT.md`). Stepping up to high: no shader compiled at the switch, one frame of ~0.13 s (was ~0.9 s) |
| UI-19 | No leaks during long-duration tests | ✅ | 10-minute soak on the A2000 (`npm run e2e:soak`): 39 laps, 234 station visits; JS heap after GC 23.1 → 23.1 MB, geometries 79 → 79, textures 31 → 31, shader programs 41 → 41, DOM nodes 152 → 152 (`PERFORMANCE_REPORT.md`) |
| UI-20 | Visual review and screenshot evidence | ✅ | `THREE_D_VISUAL_AUDIT.md`, `evidence/*.jpg` |
| UI-21 | Integrations show real status and receipts | ✅ | e2e "integrations: a real test call…"; unprobed checks show "not checked" |
| UI-22 | No fake controls, activity or misleading status | ✅ | motion only from real activity; no pause/resume/reassign buttons the backend cannot do; "ok" for unprobed checks removed |
| UI-23 | Complete user documentation | ✅ | `USER_GUIDE.md` §3 (Integrations, the 3D command centre) |

## Product experience score

22 / 23 UI checks pass (96 %); one is partial (UI-04: configuration stays in the terminal by
design). This is a product score, separate from the 47 / 49 operational score.
