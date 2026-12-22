# NEXUS AI user guide

This guide is for the owner using NEXUS day to day. Setup, the scheduler, backups and
troubleshooting are in [OPERATIONS](OPERATIONS.md); the rules on what NEXUS may do are in
[AUTONOMY](AUTONOMY.md).

## 1. What NEXUS does for you

Every night (12:10 AM, when the PC is plugged in, awake or allowed to wake, and you are signed in)
NEXUS:

1. refreshes the list of your GitHub repositories (read-only);
2. rescans the oldest-scanned repositories in a network-isolated Docker sandbox;
3. reviews them with ten agents;
4. prepares verified fixes for real problems;
5. asks you before anything touches GitHub, where your policy says so;
6. backs up its database and tells you what failed.

Your existing repositories are **never written** unless you add them to the write scope
(`NEXUS_WRITE_ALLOWLIST`) and approve the change. For them, fixes stay local proposals.

## 2. Start it

```powershell
.\scripts\windows\start_nexus.ps1     # API + dashboard
```

Open <http://localhost:3000>. The dashboard only listens on this PC.

## 3. The dashboard

| Page | Use it to |
|---|---|
| **Overview** | See the 3D command centre: the avatar's state is the backend's real job state; the live activity feed and the emergency stop button. "Needs attention" lists an active stop, waiting approvals and unread alerts; numbers, categories, jobs and repairs open their page |
| **Chat** | Ask the agents a question; NEXUS picks the agent and says why, or you choose one. Chat only answers: work starts when you press its button. What stays on this PC: [AGENT_CHAT](AGENT_CHAT.md). Speak and listen: [VOICE](VOICE.md). Tick **Search the web** for an answer with linked sources: [RESEARCH](RESEARCH.md) |
| **Repositories** | See each repository's last scan: verdict (`clean`, `findings`, `partial`, `empty`, `failed`), coverage, confidence, checks per category, findings with evidence. Mark a finding a false positive or an accepted risk (reason required). Click a column name to sort |
| **Autonomous tasks** | See the job queue (scans, repairs, approvals) and the repair jobs with their patches and pull requests. Cancel a job with `uv run nexus jobs --cancel ID` |
| **Agents** | Start a repository review or a repair, follow each agent's task and messages, cancel a goal |
| **Memory** | Search what NEXUS has learned; add an instruction or decision; correct or forget an entry |
| **Autonomy & approvals** | Approve or reject pending actions; change the global limit or a repository's policy (mode, operations, files and lines per fix, pull requests a day, a note); kill switch |
| **Project creator** | Review project ideas; creating a repository always needs your approval |
| **Integrations** | See AI providers, GitHub, notifications and platform services in one place, each with a real test button (GitHub rate-limit call, provider health pass, live doctor checks) and a receipt in the test history. "Send TEST notification…" asks before it sends. Secrets are never entered here: each panel shows the terminal command that configures it (`/providers` redirects here) |
| **Updates & self-repair** | Install a newer NEXUS (tested in a separate copy first, with an automatic way back); see crashes NEXUS found in itself and let it prepare a fix for your approval: [SELF_CARE](SELF_CARE.md) |
| **Security & audit** | Check the audit chain and the effective safety policy: write scope, automatic merge, daily PR cap, sandbox, emergency stop |
| **Notifications** | Read and acknowledge alerts; see the nightly cycle runs and recover a missed one |

A pending-approval badge appears in the navigation when something waits for you. On a phone, press
**Menu** for all pages; its badge counts unread alerts and waiting approvals. A selected repository,
repair or goal is part of the address, so a bookmark or a reload opens it again.

### The 3D command centre

The stage at the top of every page is a room with six stations: **Core** (agents), **Scanner**
(repositories), **Repair forge** (autonomous tasks), **Merge gate** (approvals), **Project lab**
(project ideas) and **Audit vault** (security). The avatar walks to the station of the work the
backend is really doing, and a station glows only when it has real activity. Amber or red means
something needs you, such as approvals waiting or an engaged emergency stop.

- Click a station, or use the station list beside it (keyboard: Tab, then Enter), to open its
  page. The list also shows each station's live detail as text.
- The scene picks its quality by itself: it starts at medium, moves up to high (real-time
  shadows, more particles) if your GPU holds 60 frames per second for 10 seconds, and moves
  down if it cannot. The step up can cause one barely visible hitch (about a tenth of a second).
- Without WebGL, or while the graphics driver recovers from a reset, you get a 2D map with
  the same information. With "reduce motion" turned on in Windows, the avatar holds its pose
  and transitions are cut to 150 ms or less.

## 4. A typical morning

1. **Notifications.** Did last night's cycle run? Anything failed? A missed cycle can be
   recovered from here. It shows the plan and asks you to confirm.
2. **Autonomy & approvals.** For each pending item, read the diff (`open_pr`) or the PR and its
   checks (`merge`), then approve or reject with a reason. Approved actions run with the next
   worker; the dashboard starts one if none is running. Each approval is used once, for exactly
   the change you saw. If anything changes afterwards, NEXUS asks again.
3. **Repositories.** Look at new findings. Triage false positives with a reason; they stop
   counting against the health score and stay dismissed across scans.

## 5. Teaching NEXUS

On **Memory**, add an *instruction* (for example "never touch `apps/legacy`") or a *decision*
(for example "we stay on Prisma 7"), globally or for one repository. Only you can add these;
agents read them first when they work on that repository. NEXUS refuses anything that looks like
a secret. Wrong facts can be corrected or forgotten (with a reason); both are audited.

## 6. Giving NEXUS more or less freedom

Modes, from the most restricted to the most autonomous: 1 observe, 2 analyse, 3 assist,
4 controlled, 5 full. Set them on **Autonomy & approvals**:
- the global limit caps every repository;
- a repository policy can only make that repository stricter;
- some rules nothing can loosen, for example: no critical-risk change is ever automated, and the
  default branch is never written directly.

Start a real repository at mode 3, where every PR and every merge needs you.

## 7. Stopping everything

- **Emergency stop** (Overview button or `uv run nexus stop`): no new side effect starts, and
  queued work is cancelled with `--cancel`. `uv run nexus resume --reason "…" --confirm` lifts it.
- **Kill switch** (Autonomy page or `uv run nexus autonomy kill --reason …`): stop, plus the
  global mode set to 1 (observe), plus queued and running work cancelled.

## 8. From the command line

The same actions exist as commands; see the table in [OPERATIONS §3](OPERATIONS.md#3-daily-operation).
The most used:

```powershell
uv run nexus approvals
uv run nexus approvals approve ID --reason "diff reviewed"
uv run nexus fleet                 # scan state of every repository
uv run nexus findings <repo>
uv run nexus memory search "prisma"
```

## 9. What NEXUS will not do

- Write to a repository outside the write scope, or to any default branch directly.
- Merge anything but a low-risk, verified change at mode 5. Everything else waits for you.
- Touch CI workflows, secrets, key files or its own safety code automatically.
- Show, store or log your tokens.
- Use a paid AI service you did not configure. Local Ollama is the default.
