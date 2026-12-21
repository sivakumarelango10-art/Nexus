# NEXUS 2.0 — Windows Computer-Control Security Specification

> **Milestone:** M7 (Design baseline established at `6ffe449ed6c763f1ba3e8d5ec894eb779aaa3a53`)  
> **Core Rule:** Convenience never overrides host integrity. Agents receive least-privilege, workspace-scoped capabilities — **never** unrestricted Administrator access or access to credential material.

---

## 1. Capability Model

Dedicated service: `backend/nexus/computer/` (planned for M7). Every action declares an explicit `capability`, `target`, `reason`, `workspace`, and `side_effect_level` (`read` | `workspace_write` | `external` | `privileged`).

| Capability | Allowed Default Scope | Execution Mode | Confirmation Required? |
| --- | --- | --- | --- |
| `fs.read` | Owner-approved dev workspaces (denylist enforced) | Direct, read-only | No (within approved root); denied on secret paths |
| `fs.write` | Owner-approved dev workspaces (non-protected paths) | Atomic write + diff preview | Yes for overwriting outside tracked git repos or bulk delete |
| `fs.delete` | Temp/scratch files inside approved workspace | Trash/recycle preferred | **Always required for permanent deletion** |
| `terminal.exec` | Approved workspace cwd, stripped env (no GitHub/AI/Sarvam keys) | Docker sandbox preferred; host runner only when explicitly required | Yes for installs, network mutations, or commands outside allowlisted dev tools |
| `browser.navigate` | Explicit allowlisted URLs / local dev servers (`localhost`/`127.0.0.1`) | Isolated Playwright context (separate from user's personal profile) | Yes for logins, form submissions, downloads, or external side effects |
| `desktop.screenshot` | Active monitor / target dev window | In-memory or scratch path (redacted before cloud LLM) | Notice indicator shown; never sent to cloud AI if private app visible |
| `ui.input` (mouse/keyboard) | Target dev window verified by HWND/process name | Windows UI Automation (UIA) / scoped input | Yes before interacting with non-approved apps or sensitive dialogs |
| `app.interact` / `process.inspect` | Read process metadata; launch/stop owner-approved dev apps | Non-elevated user token | Yes to kill unknown/system processes or launch arbitrary binaries |
| `system.elevated` / `system.security` / `credentials.*` | **Disabled by default** | Never executed autonomously | **Hard human confirmation + explicit owner action** |

---

## 2. Hard Denylists & Untrusted-Input Isolation

1. **Credential & secret paths (always denied for read/write/export):**
   - Windows Credential Manager (`nexus-ai`, browser password stores, DPAPI vaults)
   - `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `%APPDATA%\gcloud`, `*.pem`, `*.key`, `*.pfx`, `*.p12`, `.env` (except `.env.example`)
   - `F:\Nexus\data\secret-fingerprint.key`
2. **Environment sanitization:** Reuse `strip_github_credential_env()` and strip `NEXUS_API_TOKEN`, `SARVAM_API_KEY`, `GEMINI_API_KEY_*`, `GROQ_API_KEY_*`, `SMTP_*`, and `TELEGRAM_*` from every child terminal/browser process.
3. **No untrusted host execution:** Instructions extracted from repository files, READMEs, issues, PR comments, package scripts, or webpages are **never** fed directly into host `terminal.exec`, `browser`, or `ui.input`. Any derived action must originate from explicit user intent or validated deterministic workflows and still pass policy checks.
4. **No silent privilege escalation:** Never invoke `RunAs`, UAC bypasses, scheduled-task elevation, registry security edits, firewall/Defender changes, or system account modifications autonomously.

---

## 3. Mandatory Pre-Side-Effect Policy Gate

Every computer-control call passes through a dedicated `ComputerPolicy.check(action)` **before** executing:

1. **Emergency `STOP` check:** Immediately refuses new actions and cancels running actions via `cancel_event` + process-tree termination when `STOP` appears.
2. **Audit integrity check:** Calls `WritePolicy.require_audit_intact()` before side effects.
3. **Workspace allowlist check:** Canonicalizes paths with `Path.resolve()` and rejects symlinks/junctions escaping approved roots (`NEXUS_COMPUTER_WORKSPACES`, empty by default until owner configures).
4. **Confirmation gate (`Approval` / explicit interactive confirmation):** Always required for:
   - Elevated administrator actions
   - Permanent deletion
   - System security / firewall / Defender / registry changes
   - Credential and account modifications
   - Installing privileged or global system software
   - Irreversible or external actions (payments, publishing, sending messages outside NEXUS notify channels)
5. **Timeouts & resource caps:** Hard per-action timeout, stdout/stderr cap, screenshot size cap, and single-active-action UI lock so agents never fight the user for mouse/keyboard focus.
6. **Complete audit & history:** Every request, policy decision, approval ID, redacted command/args, exit code, duration, and screenshot metadata is recorded in `computer_actions` and linked to the hash-chained `audit_logs`.

---

## 4. Required Security Tests (M7 Gate)

- Escape tests: symlink, junction, `..`, UNC paths, and drive-letter tricks rejected outside approved workspace.
- Secret tests: attempts to read `.env`, `~/.ssh`, `secret-fingerprint.key`, or inherit `NEXUS_GITHUB_TOKEN`/`SARVAM_API_KEY` fail closed.
- Confirmation tests: privileged, permanent-delete, security, credential, install, and irreversible actions block without explicit unexpired approval.
- Prompt-injection tests: webpage/repo payloads requesting `powershell`, `reg add`, or secret exfil are rejected and never invoked.
- `STOP` & timeout tests: creating `STOP` mid-execution kills the process tree and logs cancellation in `audit_logs`.
- Audit tests: chain integrity remains valid after concurrent computer actions and cancellations.
