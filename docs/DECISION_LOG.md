# NEXUS AI — Decision Log

Format: ADR number, date, decision, reason, consequences.

### ADR-001 · 2026-12-06 · Modular monolith (Python/FastAPI + Next.js)
One backend process owns state, policy and the queue. Reason: enforce safety rules in one place,
debuggable on a laptop, ₹0 hosting. Consequence: strict module boundaries (see ARCHITECTURE §2).

### ADR-002 · 2026-12-06 · Python package named `nexus` under `backend/`
The master spec showed `backend/app/`. A top-level import package called `app` collides easily and
says nothing; `nexus` is unambiguous. Sub-module names follow the spec.

### ADR-003 · 2026-12-06 · Grow the directory tree phase by phase
Empty placeholder folders hide what is real. Folders are created when their first module lands.

### ADR-004 · 2026-12-06 · Borrow the `gh` CLI token for Phase 1; GitHub App later
Lets discovery work today without storing any credential. The token is held in memory only.
GitHub App (short-lived installation tokens, minimal permissions) is required before 24/7 operation.

### ADR-005 · 2026-12-06 · Anonymous public-only fallback
`gh` was not logged in at audit time. Anonymous mode still provides real public data and lets the
pipeline be validated; it never marks unseen private repos as missing.

### ADR-006 · 2026-12-06 · REST over GraphQL for discovery
REST + per-call rate budgeting is simple, works anonymously, and 5 calls × ~41 repos is far below the
authenticated limit. Revisit if the portfolio grows past ~500 repos.

### ADR-007 · 2026-12-06 · Deterministic categorisation and operational classification
Rules over language, topics, name and description, with recorded reasons and an owner override
column. Unknown push permission ⇒ `read_only`. AI may suggest re-categorisation later, never silently.

### ADR-008 · 2026-12-06 · Hash-chained audit log from day one
Cheap to build now, painful to retrofit; required for the "immutable-style audit" requirement.

### ADR-009 · 2026-12-06 · API keys are never rotated to evade limits
Gemini quotas are per project and Groq per organization; the quota manager budgets per quota owner.

### ADR-010 · 2026-12-06 · Dependencies kept minimal
Runtime: fastapi, uvicorn, httpx, sqlalchemy, pydantic. Dev: pytest, ruff, pyright. Tests use
`httpx.MockTransport` instead of extra mocking libraries.

### ADR-011 · 2026-12-06 · Motion/VFX standard is a release gate
Owner requirement "perfect animation, transitions, VFX, no UI breaks or errors" is codified in
`MOTION_VFX_STANDARD.md` and enforced by automated UI gates.

### ADR-012 · 2026-12-06 · Categorise from dependency manifests, with secondary tags
Measured on the real portfolio: none of the 42 repositories has a description or topics, and the
language-presence rules labelled 34/42 as web apps. Categorisation now reads the file tree and up to
four manifests per repo (read-only, size-capped, parsed with json/tomllib/regex, never executed).
Weights: dependencies > language share (markup down-weighted, < 10 % ignored) > name keywords
(CamelCase split). Specialised categories (AI, 3D, mobile, data) win over generic web/backend only
with ≥ 5 points of dependency evidence; plain `three` alone does not qualify. Multi-stack repos keep
secondary `category_tags`. Known limit: apps calling LLMs over raw HTTP (no SDK) are not detected
as AI until the Phase 2 source scan.
