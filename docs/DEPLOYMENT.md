# NEXUS AI — Hybrid Deployment

## 1. Split of responsibilities

| Cloud (free tiers) | Local worker (`F:\Nexus`, this laptop) |
|---|---|
| Static dashboard hosting | Ollama inference |
| Scheduled lightweight workflows (metadata snapshot, notifications) | Authenticated discovery, scanning, repair |
| CI for NEXUS itself | Docker sandbox, builds, tests |
| | SQLite state, audit log, job queue |

The local worker is the single writer of state. Cloud jobs never assume it is online.

## 2. Verified constraints (2026-12-06)

- **GitHub Actions:** usage in **public** repositories remains free. Private-repository billing changed
  during 2026 (a per-minute platform charge for self-hosted runners was announced for March 2026 and
  then reported postponed; later reports describe a dollar-based allowance). Status could not be
  confirmed from GitHub's own pages at audit time → NEXUS cloud workflows will live in a **public**
  repository containing no secrets or private data, or stay within the plan's included allowance.
  Re-check [GitHub's billing docs](https://docs.github.com/billing/managing-billing-for-your-products/managing-billing-for-github-actions) before enabling.
- **Hosted dashboard ↔ local API:** a dashboard on Cloudflare Pages/Vercel cannot safely reach
  `127.0.0.1`. Options (decision in Phase 9): (a) dashboard runs locally only (default, ₹0, private);
  (b) Cloudflare Tunnel + Cloudflare Access in front of the local API (free tier, authenticated);
  (c) hosted dashboard reads a sanitized status snapshot pushed by the worker.
- **Local hardware:** i7-11850H (8C/16T), 31.7 GB RAM, RTX A2000 4 GB, F: has 58.7 GB free.
  Docker Desktop (Linux engine, 16 GB allotted). Disk is the tightest resource: clones go to
  `workspace/` with a size check before cloning and `node_modules`/venvs living only inside
  disposable containers.

## 3. Queue and recovery (Phase 9)

SQLite-backed queue: `agent_jobs(id, type, repo, priority, status, attempts, checkpoint, result, error,
lease_until)`. A worker claims a job by setting a lease; expired leases are reclaimable after restart.
Every step is idempotent (keyed by job id + step). Emergency stop: `data\STOP`.

## 4. Proposed daily schedule (Asia/Kolkata) — not active yet

07:00 inventory · 08:00 prioritise · 10:00 scan · 13:00 develop/repair · 17:00 test/review ·
20:00 contribution summary · 22:00 recovery + queue. Each slot runs only if resources and quota allow.
Implemented with Windows Task Scheduler calling `uv run nexus <job>`.
