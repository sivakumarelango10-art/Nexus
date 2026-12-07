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
| `b80d9ab` | approval #3 executed: criterion 15 evidence (46/49) | 47804047776 | ✅ | ✅ |
| `a199871` | evening reliability pass: task wrapper, health-check readiness, claimed notification delivery (D-10 to D-13) | 47812975721 | ❌ pyright on Linux: Windows-only names in the new wrapper tests | ✅ |
| `7cb86d2` | platform guards for those tests (`pyright --pythonplatform Linux`: 0 errors) | 47813387424 (11:47 UTC) | ✅ (441 passed, 11 skipped on Linux: the Windows-only wrapper tests) | ✅ |
| next | evidence for `7cb86d2`: CI, NEXUS scan #133 | checked after the push, reported in the session | | |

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
| Message | "NEXUS AI 0.1.0: first release. Operational verification 46/49: criteria 23, 24 and 30 wait for the 02:00 run, a restart and the owner's credentials; see docs/FINAL_COMPLETION_REPORT.md" |
| Preconditions | clean working tree; CI green on that exact SHA; ACCEPTANCE_MATRIX and FINAL_COMPLETION_REPORT current; gitleaks clean |
| Needs | the owner's explicit go-ahead. Tags on the public repository are not created without it. |
