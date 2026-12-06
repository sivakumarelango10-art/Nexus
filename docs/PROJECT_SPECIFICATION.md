# NEXUS AI — Project Specification

_Status: Phase 0 complete, Phase 1 implemented (read-only). Last updated 2026-12-06._

## 1. Purpose

NEXUS AI is a local-first, multi-model autonomous software-engineering agent. It inventories every
GitHub repository the owner can access, finds real defects, produces small verified patches, manages
branches/PRs under a deterministic risk policy, creates and maintains useful new projects when there is
nothing better to do, and presents all of it in a realistic, animated 3D command center.

It is a product, not a demo: nothing is "done" until it is tested, documented and shown working.

## 2. Confirmed configuration

| Item | Value |
|---|---|
| Workspace | `F:\Nexus` (NEXUS source) · `F:\Nexus\workspace\repositories\` (managed clones) |
| GitHub owner | `sivakumarelango10-art` |
| Repository scope | All repositories the authenticated account can access, subject to each repo's permissions |
| Operating model | Hybrid: free cloud tiers + this laptop as the AI/execution worker |
| Autonomy | Autonomous within the deterministic policies in `SECURITY_MODEL.md` |
| AI providers | Gemini (10 key slots), Groq (5 key slots), Ollama (local) |
| New repositories | Automatic when an idea passes the quality threshold; private by default |
| Merge policy | Auto-merge low-risk PRs after all checks; medium → review; high → blocked; critical → stop + notify |
| Daily target | ≥1 meaningful, verified contribution when justified work exists; idle days are reported, never faked |
| Budget | ₹0 additional cost |
| Timezone | Asia/Kolkata |

## 3. Owner's quality requirement for the interface (added 2026-12-06)

> "Perfect animation, transition, VFX — must not have UI breaks and errors."

This is a release gate, not a wish. It is specified in `MOTION_VFX_STANDARD.md` and enforced by the
UI gates in `TESTING_STRATEGY.md` (zero console errors, no layout shift, WebGL context-loss recovery,
reduced-motion support, frame-time budgets on the RTX A2000 4 GB).

## 4. Subsystems

1. **GitHub Intelligence** — discovery, inventory, permissions, categorisation (Phase 1 ✅).
2. **Repository Intelligence** — technology detection, scanner selection, sandboxed scans (Phase 2).
3. **AI Router** — Gemini / Groq / Ollama behind one interface, quota- and privacy-aware (Phase 3).
4. **Autonomous Repair** — minimal patches, transactional job lifecycle, rollback (Phase 4).
5. **Git & Contribution Manager** — branches, commits, PRs, journal (Phase 5).
6. **Safe Auto-merge** — risk tiers, branch-protection respect, diff pinning (Phase 6).
7. **Project Creator** — research, scoring, naming, scaffolding, multi-day maintenance (Phase 7).
8. **3D Command Center** — Next.js + R3F, avatar driven by real backend events (Phase 8).
9. **Scheduler & Hybrid Hosting** — persistent queue, checkpoints, cloud/local split (Phase 9).
10. **Memory & Audit** — SQLite + FTS5, hash-chained audit log (audit chain ✅ in Phase 1).

## 5. What "autonomous" permits and forbids

Permitted without asking (once the relevant phase is live): read, clone, scan, sandboxed tests,
feature branches, commits on feature branches, PRs, new private repos, self-improvement within
policy, merging *eligible low-risk* PRs.

Never permitted: deleting repositories, publishing secrets, rewriting history of existing projects,
bypassing branch protection, force-pushing protected branches, disabling security policy, running
untrusted repository code on the unrestricted host, irreversible DB/infra changes without approval.

## 6. Non-goals (for now)

- Unlimited 24/7 AI compute. The laptop must be on for local AI work; the cloud keeps the queue.
- Multiplying free quota by rotating keys. Explicitly forbidden (see `AI_PROVIDER_STRATEGY.md`).
- Microservices, Kubernetes, Redis, Postgres — not until a measured need exists.

## 7. Key performance indicators

| KPI | Target |
|---|---|
| Failed patches merged | 0 |
| Exposed secrets | 0 |
| Unverified merges | 0 |
| AI quota compliance | 100 % |
| Audit history | Complete, hash-chain verifiable |
| Repository coverage | All authorised repositories |
| Meaningful commits | ≥1/day target, never padded |
| UI console errors in E2E suite | 0 |
