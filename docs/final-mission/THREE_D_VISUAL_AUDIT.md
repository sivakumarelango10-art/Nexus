# 3D command centre: visual audit

Screenshots in `evidence/` were taken by Playwright on the NVIDIA RTX A2000 (Chromium, ANGLE
Direct3D 11) at 1440×900, at the **high** quality tier, from the production build against the
isolated fixture API. The data shown is fixture data (repositories named `nexus-e2e/...`), so
no private repository appears in this public repository.

| View | File | What it shows |
|---|---|---|
| Core (Overview, Agents) | `evidence/3d-core.jpg` | Wide shot of the horseshoe; the agent works at the Scanner because the fixture has a scan running |
| Scanner (Repositories) | `evidence/3d-scanner.jpg` | Avatar in the Scanning pose at the dish; data stream and holo screen on because the agent is busy |
| Repair forge (Autonomous tasks) | `evidence/3d-forge.jpg` | Bench with articulated arm; orange ring = recent repairs |
| Merge gate (Autonomy & approvals) | `evidence/3d-gate.jpg` | Portal with approval tokens; amber alert because 2 approvals wait |
| Project lab (Project creator) | `evidence/3d-lab.jpg` | Table with wireframe icosahedron and beam |
| Audit vault (Security & audit) | `evidence/3d-vault.jpg` | Hash-chained hex blocks with lock ring |
| Phone, 390×844 | `evidence/mobile-390-overview.jpg` | Stage, sideways-scrolling station strip, KPI tiles; no horizontal overflow |

## Requirements checked

| Requirement | Result | How it was checked |
|---|---|---|
| Six distinct stations, each its own silhouette and function | Pass | Screenshots; `Stations.tsx` (Core, Scanner, Forge, Gate, Lab, Vault) |
| Rigged humanoid built in Blender, no paid or unlicensed asset | Pass | `assets-src/avatar/build_avatar.py`; `THREE_D_ASSET_INVENTORY.md` |
| Clips Idle, Walking, Discovering, Scanning, Repairing, Reviewing, Creating, Coordinating, EmergencyStopped | Pass | Read from the exported GLB (9 clips, 57 channels each) |
| PBR materials | Pass | Clear-coat shell and visor, metal joints, emissive accent; image-based lighting from Lightformers |
| Data-driven, motion only from real activity | Pass | `stationActivity(state)` drives station glow, conduits, alerts and the fleet wall (one tile per repository, lit when scanned). e2e: "live scene follows a backend event it did not cause" |
| Avatar follows the backend's real job state | Pass | e2e gate 10 |
| Interactive stations | Pass | Hover lifts and labels a station; click opens its view (checked in the browser); the station strip does the same by keyboard (e2e) |
| Camera framing | Pass after one fix | Audit-vault view looked through the core reactor; it now uses an off-axis camera (`cameraFor`, checked in the browser) |
| Performance budget on the A2000 | Pass | `PERFORMANCE_REPORT.md` (p95 16.70 ms at high, 113 draw calls) |
| LOD | Pass | Low tier loads `avatar-lod1.glb` (6k triangles) |
| WebGL loss, no WebGL, reduced motion | Pass | e2e gates 4, 5 and 6 |

## Honest limits

- The avatar is a stylised android with rigid armour segments, not a photoreal human. Fingers
  do not move.
- The 2D fallback map shows the same stations and data but none of the 3D detail.
- Stepping up to the high tier costs one frame of about 0.13 s, about 10 s after load (it was
  about 0.9 s before the shader warm-up). See `PERFORMANCE_REPORT.md`.
