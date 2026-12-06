# NEXUS AI — Testing Strategy

## 1. Layers

| Layer | Tooling | Runs | Notes |
|---|---|---|---|
| Unit | pytest | every change | No network; GitHub faked with `httpx.MockTransport` |
| Integration | pytest + temp SQLite | every change | Full discovery against a fake GitHub with pagination, empty repos, forks, archived, revoked |
| Live (opt-in) | `pytest -m live` | manually | Real GitHub API, read-only |
| Static | ruff, pyright | every change | |
| Sandbox / security (Phase 2+) | pytest + Docker | pre-merge | Prove container cannot read host files or reach network |
| Frontend unit (Phase 8) | Vitest + Testing Library | every change | |
| E2E (Phase 8) | Playwright | pre-merge | See UI gates below |
| End-to-end agent (Phase 5–6) | disposable fixture repo `nexus-sandbox-fixture` | pre-enable | scan → bug → patch → test → branch → commit → PR → merge-eligibility |

Rule: automatic merging is never exercised against production repositories during development.

## 2. Commands

```powershell
uv run pytest                  # unit + integration
uv run pytest -m live          # read-only live GitHub checks
uv run ruff check backend tests
uv run pyright
```

## 3. UI release gates (owner requirement: no breaks, no errors)

A dashboard build fails if any of these fail:

1. **Zero console errors and zero unhandled rejections** on every route, captured by a Playwright
   fixture that fails the test on `console.error`/`pageerror`.
2. **No layout shift:** CLS = 0 on every route after load; no element overflows the viewport at
   1280×720, 1440×900, 1920×1080 and 768×1024.
3. **Visual regression:** Playwright screenshots per route vs. approved baselines (3D canvas masked;
   tested separately).
4. **WebGL resilience:** test forces `WEBGL_lose_context.loseContext()` → UI shows the 2D fallback
   without errors → `restoreContext()` → scene recovers.
5. **No-WebGL path:** launch with WebGL disabled → full dashboard works in 2D mode.
6. **Reduced motion:** with `prefers-reduced-motion: reduce`, no transform/parallax animation runs
   longer than 150 ms; information is never conveyed by motion alone.
7. **Performance:** on the RTX A2000, the command-center scene holds p95 frame time ≤ 16.7 ms at
   "High" and ≤ 33 ms at "Low"; 10-minute soak shows no JS heap or GPU memory growth > 10 %.
8. **Accessibility:** axe-core reports zero serious/critical issues.
9. **Error boundaries:** every panel is wrapped; a thrown error in one panel renders its fallback
   while the rest of the dashboard keeps working (tested by injecting a fault).
10. **Real data only:** E2E asserts the avatar state equals the backend's current job state.

## 4. Phase acceptance

A phase is complete only with: acceptance criteria met, tests passing (output recorded in the phase
report), security review notes, docs updated, a recovery test, and no known blocker bugs.
