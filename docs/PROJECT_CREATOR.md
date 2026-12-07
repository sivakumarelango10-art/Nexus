# Project creator

NEXUS can propose new projects that fit the owner's portfolio and, **with the owner's approval**,
create a private starter repository for one of them. Code: `backend/nexus/creator/`.

## 1. Flow

1. **Ideas.** Weekly (or on demand) an AI model proposes up to 5 ideas as JSON:
   - name, title, problem, audience, features and roadmap;
   - a template;
   - self-ratings for usefulness, novelty, portfolio fit and difficulty.

   The prompt lists only **public** repository names; private names never reach a cloud model.
2. **Scoring** (local, deterministic):
   - `0.35·usefulness + 0.25·novelty + 0.25·fit + 0.15·(6 − difficulty)`;
   - −2 when the name/title overlaps an existing repository by 50% or more;
   - −1 when the problem or features are underspecified.

   Names must be valid repository names. Typographic dashes (‑ – —) are folded to `-`; anything
   else invalid is rejected.
3. **Approval.** The best idea at or above `NEXUS_MIN_IDEA_SCORE` (3.0) becomes an approval request
   (`create_repo`, pinned to the name) and an `approval_required` alert. Nothing is created yet.
   No autonomy mode skips this step.
4. **Creation** (after approval):
   - budget check: `NEXUS_MAX_NEW_REPOS_PER_WEEK`, default 1;
   - name availability on GitHub;
   - create a **private** repository;
   - commit the rendered template to `main` in one commit, then audit it as `project.created`.

   If any step fails, the idea is marked `rejected` with the error.

```powershell
uv run nexus ideas generate
```
```powershell
uv run nexus ideas
```
```powershell
uv run nexus create
```
`create` requests approval for the best idea. Approve it with `uv run nexus approvals approve ID
--reason "…"` and the next worker run creates the repository. The dashboard's **Project creator**
page shows ideas, scores and reasons.

## 2. Templates

| Template | Contents | Run | Test |
|---|---|---|---|
| `python-cli` | package with `main()`, `pytest.ini`, a test calling `main([])` | `python -m <module>` | `pytest` |
| `fastapi-service` | FastAPI app with `/health`, a `TestClient` test | `uvicorn <module>.main:app --reload` | `pytest` |
| `node-typescript` | strict TypeScript, `greet()` in `src/`, a `node:test` test of the built output | `npm install && npm run build` | `npm test` (builds, then runs `node --test`) |

Every template also gets a README, a ROADMAP from the idea's milestones, and a `.gitignore` that
excludes `.env*` (keeping `.env.example`). Idea text is sanitised before it goes into Markdown:
HTML is removed, link and image syntax is neutralised, and headings can't be injected.

## 3. Verification (Workflow K)

`tests/integration/test_creator_templates_sandbox.py` renders every template and runs it in the
real Docker sandbox, the same way a scan would: install with network, then test or build
**without** network.

```powershell
uv run pytest -m docker tests/integration/test_creator_templates_sandbox.py
```

Result on 2026-12-07: **4 passed** (all three templates plus a check that every template has a
plan). The first run found a real defect: the `node-typescript` test script `node --test test/`
fails on Node 22 (`Cannot find module '/work/test'`), so every generated TypeScript project would
have shipped with a failing `npm test`. The script now uses Node's default test discovery, and the
template's placeholder `1 + 1` test was replaced by a test of the code it ships. No repository
had been created from that template, so nothing on GitHub was affected.

Unit tests (`tests/unit/test_creator.py`) cover scoring, name rules, hostile idea text, private
creation against a fake GitHub, and existing-name rejection.

**Verified live (2026-12-07 10:48 UTC):** the owner approved #3 (`mindvault-cli`,
`python-cli`). The worker created the private repository and committed exactly the 9 rendered
files. Each file's SHA-256 on GitHub equals the manifest reviewed before approval, and the
`project.created` audit entry records the same `manifest_sha256`. Approvals requested from now on
also store that manifest, and execution refuses content that changed after approval.

## 4. Limits

- At most `NEXUS_MAX_NEW_REPOS_PER_WEEK` (1) new repositories.
- New repositories are private (`NEXUS_NEW_REPO_VISIBILITY=private`). Public needs an explicit
  owner decision.
- `NEXUS_AUTO_CREATE_PROJECTS=false` stops the weekly idea step entirely.
- Generated projects are starters, not products. Their CI, licence and further development are
  up to the owner.
