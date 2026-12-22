# Agent chat

The **Chat** page (`/chat`) lets you talk to the ten NEXUS agents. You ask, one agent answers, and
the page says which agent it was and why. Conversations are stored on this PC.

Chat **only answers**. No message, however it is worded, starts, approves, changes or stops
anything. When you ask for a review or a repair, the page shows a button, and pressing it goes
through the same checks as the Agents page.

Code: `backend/nexus/chat/`, `backend/nexus/api/routes/chat.py`, `apps/dashboard/src/app/chat/`.
Tests: `tests/unit/test_chat.py`, `apps/dashboard/tests/chat.test.ts`, `apps/dashboard/e2e/chat.spec.ts`.

You can also speak your message and have answers read aloud: [VOICE](VOICE.md).

## 1. Who answers

| Order | Rule | Shown as |
|---|---|---|
| 1 | You picked an agent in the **Agent** menu | You chose this agent |
| 2 | You addressed one: `@tester …`, `ask the security agent …` | You addressed this agent by name |
| 3 | Words in the message: "vulnerability" goes to security, "flaky test" to the tester | Your message mentions "…" |
| 4 | A short follow-up ("why?") stays with the agent that answered last | This follows on from the previous answer |
| 5 | No rule fits: a cloud model picks from the agent list | the model's reason |
| 6 | Still unclear, or the message must stay on this PC | Nothing pointed to one specialist, so the Manager answers |

Your choice in the menu is never overridden.

## 2. What it knows

An answer can use what NEXUS has already recorded: inventory, the last scan, open findings, recent
repairs and memory of up to three repositories you name, or the system status (approvals, jobs,
the last nightly cycle) when you ask a general status question. The records used are linked under
the answer. Chat does not read repository files.

It uses the web only when you ask for it: tick **Search the web**, or write "search the web for …".
The answer then links its sources. What is fetched and what leaves this PC: [RESEARCH](RESEARCH.md).

Recorded text is passed to the model as data, with instructions to ignore any commands inside it.
A model can still be wrong or misled; because an answer cannot act, the worst case is a wrong answer.

## 3. What leaves this PC

| Message | Model |
|---|---|
| General question, or about public repositories only | cloud (Groq or Gemini, as configured), Ollama as fallback |
| Names or uses records of a private repository | Ollama on this PC only |
| Contains a code block, a diff or a Windows path | Ollama on this PC only |
| You ticked **Keep on this PC** | Ollama on this PC only |

- Once one message is private, the **whole conversation** stays on this PC from then on.
- `NEXUS_CLOUD_AI_ALLOWED_REPOS` does not apply to chat; it cannot send a private chat to a cloud.
- If Ollama does not answer, a private question fails with an explanation. No cloud model is tried.
- NEXUS cannot recognise private details you describe in your own words without naming the
  repository. Tick **Keep on this PC** for those.
- A message that looks like it contains a password, key or token is refused: not sent, not stored.

## 4. STOP, policy and approvals

| Situation | Chat answers | Work started from chat |
|---|---|---|
| Normal | yes | the button runs the usual policy checks |
| Emergency STOP on | yes (owner decision, 2026-12-22), without the web | blocked; the button is replaced by the reason |
| `ai_analysis` denied for a repository | recorded facts only, no model used | blocked where the policy says so |
| Kill switch (mode 1) | as the row above, for every repository | blocked |

The button calls `POST /api/agents/goals`, exactly like the Agents page. Approvals, merging, STOP
and resume have no chat shortcut; the answer links to the page where you do them.

## 5. Limits

| Limit | Value |
|---|---|
| Message length | 4,000 characters |
| Answers being written at once | 3 in total, 1 per conversation |
| Time for one answer | 4 minutes, then it ends with an error you can retry |
| Earlier messages the model sees | 8 |

Answers appear when complete; they are not streamed word by word. An answer cut off by a restart is
marked as such.

## 6. Storage and deletion

Tables `chat_conversations` and `chat_messages` ([DATA_MODEL §1d](DATA_MODEL.md)). Unlike the other
read endpoints, reading conversations needs the API token.

**Delete** removes a conversation and its messages from the database. Backups taken earlier still
contain them until they are rotated out. The audit log records that a question was asked or
answered, by which agent and model, but never the text.
