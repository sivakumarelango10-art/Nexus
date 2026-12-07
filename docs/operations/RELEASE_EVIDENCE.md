# Release evidence

What was verified for each commit of the 0.1.0 release candidate on `main`. CI results are read
from GitHub Actions after the push, never written in advance. A commit that only records CI
results is checked the same way; its own result is given in the session report.

## Commits

| Commit | What | CI run | Backend | Dashboard |
|---|---|---|---|---|
| `c35e3a5` | the 25 completion documents, acceptance matrix, final report | 47761702616 | ✅ | ✅ |
| `d734f9b` | records CI green on `c35e3a5` | 47761924065 | ✅ | ✅ |
| `eab8af9` | `nexus notify check` | (pushed together with `63c7a2d`; CI ran on the tip) | | |
| `63c7a2d` | closure pass: fleet rescan results, restart drill, notification check | 47789207885 | ✅ | ✅ |
| `9915363` | afternoon fixes: log isolation, approval content pin, scanner prerequisite, notification classification and receipts, wrapper trace | 47797485024 | ✅ | ✅ |
| `cc82148` | fleet freshness (D-09), evidence for `9915363` and scan #132 | 47799071718 | ✅ | ✅ |
| next | approval #3 executed: criterion 15 evidence | checked after the push, reported in the session | | |

## Local gates on the working tree before the afternoon commit (2026-12-07)

| Gate | Result |
|---|---|
| `ruff check backend tests` | clean |
| `pyright` | 0 errors |
| `pytest` (default markers) | 452 passed, 5 deselected (evening pass; 431 at `cc82148`) |
| `pytest -m docker` | 4 passed |
| `pytest -m live` | 1 passed (read-only GitHub) |
| `gitleaks git .` / `gitleaks dir docs` | no unreviewed leaks |
| `pip-audit` (runtime requirements) | no known vulnerabilities |
| `npm audit` (apps/dashboard, prod and all) | 0 vulnerabilities |

The dashboard was not changed in this pass, so its last full run stands: vitest 18 passed,
Playwright 48 passed, `next build` passed, ESLint 0 warnings, tsc clean (CI runs the dashboard
job on every push).

## Tag proposal (not created)

| | |
|---|---|
| Tag | `0.1.0` (annotated) |
| Target | the final commit on `main` once its CI is green |
| Message | "NEXUS AI 0.1.0: first release. Operational verification blocked on 4 owner/time items; see docs/FINAL_COMPLETION_REPORT.md" |
| Preconditions | clean working tree; CI green on that exact SHA; ACCEPTANCE_MATRIX and FINAL_COMPLETION_REPORT current; gitleaks clean |
| Needs | the owner's explicit go-ahead. Tags on the public repository are not created without it. |
