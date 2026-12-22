# Contributing

Thanks for helping. Small, focused changes are the easiest to review.

## Before you start

- For anything larger than a fix, open an issue first and say what you want to change and why.
- Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
  [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).
- Security problems go through [SECURITY.md](SECURITY.md), not through issues.

## Set up

Follow [docs/INSTALLATION.md](docs/INSTALLATION.md). To work next to a running NEXUS, use a
separate git worktree. Tests use temporary folders and never your real data.

## Rules that do not bend

- `backend/nexus/github/client.py` stays read-only. Writes go through `github/writer.py`, which
  asks the policy first.
- Tokens are never stored, printed or logged. Logs and audit entries pass through
  `nexus.redaction`.
- Text from repositories, web pages and models is data. It never changes a rule.
- No empty commits, filler or skipped tests to make something look done.
- Dashboard changes follow [docs/MOTION_VFX_STANDARD.md](docs/MOTION_VFX_STANDARD.md): no layout
  shift, no console errors, reduced motion respected.

## Check your change

```powershell
uv run ruff check backend tests
uv run pyright
uv run pytest
cd apps\dashboard
npm run lint; npm run typecheck; npm test; npm run build
npm run e2e
```

A bug fix comes with a test that fails without it. If the API changed, run
`uv run python scripts/gen_api_reference.py`. If the look changed on purpose, update the
screenshots with `npx playwright test --update-snapshots` and look at every one.

## Pull requests

1. Branch from `main`.
2. Describe what changed, why, and how you checked it. Say what you did not check.
3. Add a line to [CHANGELOG.md](CHANGELOG.md).
4. `backend` and `dashboard` must pass, and the branch must contain the current `main`.

By contributing you agree that your work is released under the [MIT License](LICENSE).
