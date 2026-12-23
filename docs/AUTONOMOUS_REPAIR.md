# Autonomous repair

How NEXUS turns a scan finding into a verified fix, a pull request and, only when every condition
holds, a merge. The code lives in `backend/nexus/repair/` (`service.py`, `edits.py`,
`generator.py`, `merge_gate.py`) and `backend/nexus/core/policy/` (`risk.py`, `autonomy.py`,
`write_policy.py`). The GitHub writer is `backend/nexus/github/writer.py`.

## 1. Which findings are repaired

- Only `confirmed` or `probable` findings from the repository's **latest** complete or partial
  scan. Smells and info are never repaired automatically.
- The finding must be `open`. One change at a time per finding: a finding with a pending
  approval or an open NEXUS PR is skipped. A finding the owner rejected is not proposed again
  for 30 days.
- The repository's autonomy policy decides whether a patch may even be prepared
  (`propose_patch`), and which categories (`lint`, `test`, `dependency`, …) may be repaired
  (`docs/AUTONOMY.md`).
- The managed clone must be at exactly the commit the scan saw. Otherwise: "repository moved
  since the scan; rescan before repairing".
- NEXUS's own crashes go through the same steps, started from **Updates & self-repair**
  ([SELF_CARE §5](SELF_CARE.md)).

## 2. The steps

The whole flow runs as one call (`nexus repair`, the fixture E2E) or as separate agent tasks
(`nexus agents repair`; developer → tester → security → reviewer → devops → documentation, see
`docs/AGENT_SYSTEM.md`). Both run the same functions.

1. **Develop** (`develop_patch`). The model sees the finding, the file and up to two related
   files, plus feedback from earlier attempts and earlier *failed fixes from long-term memory*.
   It answers with search/replace edits. Model output is untrusted:
   - paths must stay inside the working copy;
   - no symlinks or binary files;
   - each `search` must match exactly once;
   - at most 8 edits.
   The edits are applied to a **fresh copy** of the clone, never the clone itself.
2. **Classify the risk** (`classify_changes`). Deterministic, based on paths and size:

   | Tier | Examples |
   |---|---|
   | `critical` | `.env*` (not `.env.example`), key files, `secrets/`, `.github/workflows/`, CODEOWNERS, NEXUS's own policy, audit and writer code. Never automated: recorded as `blocked`. |
   | `high` | auth, sessions, tokens, payments, migrations, Docker/infra, security middleware, more than 10 files or 300 lines |
   | `medium` | dependency manifests and lockfiles, build configuration, more than 3 files or 60 lines, deletions |
   | `low` | everything else |

3. **Verify** (`verify_patch`). The patched copy is rescanned in the Docker sandbox (no network
   for code execution). The patch passes only if all of these hold:
   - the original finding is gone;
   - no new `confirmed`/`probable` finding appeared;
   - coverage did not drop, so "it passes because the install broke" cannot happen.
   On failure the tester's reasons go back to the developer for **one** more attempt (two in
   total), then the job is `failed` and the finding reopens.
4. **Record the proposal** (`record_proposal`). The verified file contents, the diff and its
   SHA-256 (`diff_hash`) are stored on the `repair_jobs` row (status `proposed`).
5. **Route** (`route_proposal`). The autonomy policy decides:
   - `deny`: keep it as a local proposal (existing repositories outside the write scope);
   - `approval`: ask a person, pinned to `diff_hash` (`docs/AUTONOMY.md` §4);
   - `allow`: publish now.
6. **Publish** (`publish`). Before any write:
   - stop file, write scope, mode and approval are checked again;
   - the default branch must still be at the verified base (otherwise "stale base");
   - the stored patch is checked against the approved diff, rebuilt from the base commit.

   Then it creates a `nexus/fix/<rule>-<fingerprint>-<job>` branch, commits through the Git
   Data API (never `force`) and opens the PR with the problem, fix, risk, verification evidence
   and diff.
7. **Merge** (`try_merge` + `merge_gate.evaluate`). Every condition must hold:
   - merge permitted by the policy;
   - for anything but `low` risk, or below mode 5, a person's approval pinned to the PR's head
     SHA;
   - verification passed;
   - PR open, not a draft, opened by NEXUS, the right head and base, not from a fork, at the
     pinned SHA, mergeable;
   - file list and line counts equal the verified patch;
   - CI finished and passed (no CI is allowed and stated).

   The merge is a squash pinned to the head SHA; then the branch is deleted, the finding is
   marked `fixed` and the next scan confirms it.

## 3. When something fails

| Failure | Result |
|---|---|
| Edits do not apply | Retried with the reason; then `failed` |
| Verification fails or adds a finding | Retried with the tester's reasons; then `failed`, finding `open` |
| Critical path touched | `blocked`, finding `open`, nothing written |
| A write fails after the branch exists | Branch deleted (`rolled_back`), unless the repository's rollback is `keep_branch` |
| Merge gate says no | PR left open with a comment listing the reasons (once per distinct set of reasons) |

Approval-specific failures (stale, duplicate, changed diff or head, interruption, rate limit)
are listed in `docs/AUTONOMY.md` §4, "When something goes wrong".

## 4. What is guaranteed

- Nothing reaches GitHub unless it was verified in the sandbox and passed the policy checked
  again at the moment of writing.
- What is committed is byte-for-byte the diff that was verified (and approved, where needed).
- The default branch of a real repository is never written directly. Branch updates never
  force. Only `nexus/*` branches are deleted.
- Every step is in the hash-chained audit log (`nexus audit-verify`).

## 5. Evidence

- Unit tests: `tests/unit/test_repair.py`, `tests/unit/test_autonomy.py`,
  `tests/unit/test_approval_failures.py`, and `tests/unit/test_agents.py` (agent repair end to end).
- Real GitHub, private fixture only:
  - PR #1 merged automatically (Phase 10);
  - PR #2 opened and merged only after two approvals given from the dashboard (2026-12-06,
    merge `d2bea17`).
- Real repositories of the owner: **no write has ever been made.** They are outside the write
  scope, so verified fixes stay local proposals. `docs/FLEET_FINDINGS.md` lists the current
  proposals, which need the owner's approval.

## 6. Commands

```powershell
uv run nexus repair <repo> --dry-run              # develop + verify, never write
uv run nexus repair <repo> --finding N            # one finding (publishes only where allowed)
uv run nexus agents repair <repo> --run           # the same through the agents
uv run nexus approvals                            # what waits for you
uv run nexus approvals approve ID --reason "..."  # carried out by the next worker/cycle
uv run nexus merge-pending                        # re-check the merge gate for open PRs
uv run nexus fixture e2e                          # the whole loop on the private fixture
```
