# Notifications

NEXUS raises an alert for events that need you, not for every log line. Every alert is stored in
SQLite (`notifications`, plus one `notification_deliveries` row per channel) and shown in the
dashboard. Before an alert is stored or sent, its text is redacted (tokens, keys, passwords),
stripped of control characters and length-limited.

## 1. Channel status (2026-12-07)

| Channel | Configured here | Evidence |
|---|---|---|
| Dashboard notification centre | always on | in daily use |
| Windows desktop toast | yes (`NEXUS_NOTIFY_DESKTOP=true`) | **40 real deliveries, 0 failed** (`notification_deliveries`, 2026-12-07 17:00 IST; all 40 predate the receipt column, so their `receipt` is empty, and the history is intact after the additive migration) |
| Email (SMTP) | **yes** (Gmail, 587 STARTTLS, 2026-12-07) | **Live test 2026-12-07 ~21:50 IST, TEST `8AB7EA` (notification #45):** Gmail accepted the message (`SMTP server accepted…`, attempt 2; attempt 1 failed because the stored app password was malformed, see below). **Arrived: confirmed by the owner** ("Yes, both arrived"), recorded in the audit log as `notify.test_arrival` #569 (Telegram) and #570 (email). |
| Telegram bot | **yes** (`@NexusAI_Notify2026_bot`, private chat) | **Live test, same TEST `8AB7EA`:** Bot API created `message_id 4`. **Arrived: confirmed by the owner** ("Yes, both arrived"), recorded in the audit log as `notify.test_arrival` #569 (Telegram) and #570 (email). |

Email and Telegram stay "not live-tested" until you configure them and a real test alert arrives
(section 4). On 2026-12-07 (15:30 and again 17:00 IST) `nexus notify check` reported neither configured (no SMTP or Telegram
settings, neither secret stored): the live test is **blocked on the owner's credentials**.
Failure handling (retry with backoff, permanent failures not retried, a broken channel never
stopping a cycle) and duplicate prevention (dedupe window, escalation re-sent) are verified by
`tests/unit/test_notifications.py` with fake SMTP and HTTP, not against the real services.

### Set-up incident, 2026-12-07 (what went wrong and what changed)

- **Telegram "no message seen yet"**: not a token, webhook or polling problem. Read-only
  diagnosis: `getMe` OK (the right bot), no webhook, no 409 conflict, long polling worked, 2
  pending updates from one private chat. The wizard checked once, when Enter was pressed. The
  first time, the message was typed into the terminal and the bot had no update yet (its first
  update came seconds later). The second check found the chat. **Changed:** the wizard now
  polls for up to 120 s after Enter, and the prompt says "in the Telegram app (not here)".
- **Email `SMTPServerDisconnected`**: TCP, EHLO and STARTTLS were fine; Gmail dropped the
  connection at login. The stored value was 6 groups of 4 letters, where a Gmail app password
  has 4. The last 4 groups logged in (`235`), so the value was re-stored without the 2 extra
  groups, and the retry was accepted. **Changed:** the wizard refuses a Gmail app password that
  is not 16 letters (spaces optional) and a bot token of the wrong shape, and says what shape
  it expected without echoing anything.
- **Settings lost**: the wizard wrote `.env` only at the end, so the email settings were lost
  when the Telegram step stopped. **Changed:** each finished section is saved at once.
- **A secret typed at a visible prompt**: it was refused, as before, and never saved. The
  wizard now says so explicitly and advises revoking it, because it was visible on screen.

## 2. Events

| Event | Category | Severity |
|---|---|---|
| Cycle started / completed with every job fine | `cycle_started` / `cycle_completed` | INFO / SUCCESS |
| Cycle completed with failed jobs, failed scans or postponed work | `cycle_completed` | WARNING |
| Cycle failed | `cycle_failed` | ERROR |
| Cycle interrupted (shutdown, restart, crash, kill) | `cycle_interrupted` | ERROR |
| Cycle "running" but silent for `NEXUS_CYCLE_STALE_MINUTES` | `cycle_unresponsive` | WARNING |
| Second cycle requested while one runs (skipped) | `cycle_skipped` | WARNING |
| Scheduled run never started (PC off or asleep, signed out, on battery) | `cycle_missed` | ERROR |
| Docker not running: scans postponed | `sandbox_unavailable` | WARNING |
| GitHub authentication failed | `github_auth` | ERROR |
| AI provider unavailable or quota exhausted | `ai_provider` | ERROR |
| Repository scan failed | `scan_failed` | WARNING |
| Backup failed (the cycle continues) | `backup_failed` | ERROR |
| Database integrity or audit-chain check failed (the cycle stops) | `db_integrity` | CRITICAL |
| Worker crashed or stalled (expired leases re-queued) | `worker_crash` | WARNING |
| Critical security finding in a scan | `security_issue` | CRITICAL |
| An action needs your approval | `approval_required` | WARNING |
| A repair failed or its branch was rolled back | `repair_failed` | WARNING |
| NEXUS opened a pull request | `pr_opened` | SUCCESS |
| A NEXUS pull request was merged | `pr_merged` | SUCCESS |

## 3. Configure the channels

**Guided set-up (recommended).** In your own terminal:

```powershell
uv run nexus notify setup
```

It asks for the non-secret settings (addresses, SMTP server, chat id) and writes them to
`.env`. The SMTP app password and the bot token are typed at a hidden prompt straight into
Windows Credential Manager: they never appear on screen, in shell history, in `.env` or in a
log. For Telegram it finds the chat id once you have sent your bot a message. It then sends one
ERROR-level message titled **NEXUS TEST notification <test id>**, shows each channel's status
and receipt, and asks whether each message arrived. Your answer is stored in the audit log
(`notify.test_arrival`) as the evidence for section 1. The command refuses to run without a
terminal, so nothing can drive it unattended. It sends only outbound mail and never reads a
mailbox. Restart the API afterwards so it picks up the new settings.

The manual steps below do the same thing by hand.

All channels are free and optional. Secrets never go in `.env` or in chat. Store them in Windows
Credential Manager, where you type them at a hidden prompt:

```powershell
uv run nexus keys set NEXUS_SMTP_PASSWORD
```
```powershell
uv run nexus keys set NEXUS_TELEGRAM_BOT_TOKEN
```
`uv run nexus keys list` shows only whether each secret is set, never its value.

| Channel | Settings in `.env` | Minimum severity (default) |
|---|---|---|
| Desktop toast | `NEXUS_NOTIFY_DESKTOP=true` | `NEXUS_NOTIFY_DESKTOP_MIN=WARNING` |
| Email | `NEXUS_NOTIFY_EMAIL_TO`, `NEXUS_NOTIFY_EMAIL_FROM`, `NEXUS_SMTP_HOST`, `NEXUS_SMTP_PORT` (587 STARTTLS, 465 TLS), `NEXUS_SMTP_USER` | `NEXUS_NOTIFY_EMAIL_MIN=ERROR` |
| Telegram | `NEXUS_TELEGRAM_CHAT_ID` | `NEXUS_NOTIFY_TELEGRAM_MIN=ERROR` |

**Email checklist:**
1. Use an SMTP account you own. Gmail needs 2-step verification and an *app password*.
2. Set the four `.env` values above and store `NEXUS_SMTP_PASSWORD` with `nexus keys set`.
3. Run `uv run nexus notify check`. It names any missing or malformed setting, never a value.
4. Restart the API.
5. Send a test (section 4) and confirm the mail arrives.

**Telegram checklist:**
1. Create a bot with @BotFather.
2. Store its token with `nexus keys set NEXUS_TELEGRAM_BOT_TOKEN`.
3. Send the bot any message from the account or group that should get alerts.
4. Run `uv run nexus notify telegram-chats` and put the id it prints in `.env` as
   `NEXUS_TELEGRAM_CHAT_ID`. The token is never printed.
5. Run `uv run nexus notify check`, restart the API and send a test.

Desktop toasts use the built-in Windows PowerShell 5.1, so nothing is installed. Focus or Do not
disturb hides the banner, but the toast still lands in the notification centre (Win+N).

Other settings:
- `NEXUS_NOTIFY_MUTE=scan_failed,cycle_started`: these categories are kept in the dashboard but
  not sent.
- `NEXUS_NOTIFY_DEDUPE_MINUTES=360`: a repeat of the same unacknowledged alert only increases
  its `×N` counter. An escalation to a higher severity is sent again.
- `NEXUS_NOTIFY_RETENTION_DAYS=90`: acknowledged alerts older than this are deleted.
  Unacknowledged alerts are kept.

## 4. Check and test delivery

```powershell
uv run nexus notify check
```
Lists the channels that are on and any configuration problem: a half-configured channel (for
example an SMTP host without `NEXUS_NOTIFY_EMAIL_TO`, which leaves email off), a stored token
without a chat id or the reverse, a malformed address or chat id, an unknown minimum severity.
It never prints a value. Exit code 1 when there is a problem; `nexus doctor` shows the first one.

```powershell
uv run nexus notify test --severity ERROR
```
This prints the stored alert with each channel's delivery status and **receipt**. An INFO test
stays dashboard-only when the channel minimums are higher, as designed. The dashboard has a
*Send test alert* button (WARNING).

What a receipt proves, and what it does not:

| Channel | Receipt on success | Proves | Does not prove |
|---|---|---|---|
| Email | `SMTP server accepted the message (delivery to the inbox is not confirmed)` | your SMTP server took the message (250) | that it reached the inbox: it can still bounce later or land in spam. Check the inbox. |
| Telegram | `telegram message_id N` | the Bot API created message N in the configured chat | that someone read it |
| Desktop | `shown by Windows` | the toast call succeeded | that Focus Assist did not hide it |

So a live test counts as passed when the receipt is there **and** you have seen the message
arrive. Record both in section 1.

## 5. Delivery, retries and failures

- A failed send is retried after 1, 2, 4 and 8 minutes (5 attempts in all).
- Errors that cannot succeed fail at once:
  - email: login rejected (535), and any 5xx answer, such as a refused sender or recipient
    (550, 553) or a message that is too large (552);
  - Telegram: HTTP 400, 401, 403 or 404 (bad token, unknown chat, bot blocked);
  - a channel that was switched off.
- Temporary errors follow the retry schedule: SMTP 4xx (greylisting, 421), a dropped
  connection, a timeout or DNS failure, Telegram 429 or 5xx, and a Telegram reply without a
  message id.
- Error texts never contain the password, the bot token or the recipient address.
- Pending retries are sent by the API health loop (every 5 minutes) and at the end of each cycle.
  To send them by hand:
  ```powershell
  uv run nexus notify deliver
  ```
- The dashboard shows each channel's status per alert (`desktop sent`, `email failed ×5`).
  Hover to see the error.
- Recording and delivering alerts never raises an error, so a broken channel cannot stop the
  worker, the scheduler or a cycle.
- **Each delivery is claimed, sent and recorded in three separate steps.** The claim marks the
  row `sending` and saves the attempt count before anything is sent. Only one process can
  claim a row (compare-and-set), so when the API, the worker and the sign-in check deliver at the
  same moment, each alert is sent by one of them. If NEXUS stops mid-send (restart, sign-out), the row stays `sending` for 10 minutes
  (`SEND_LEASE`), then it is due again. That retry can repeat a message the provider had already
  accepted: delivery is *at least once*, never silently dropped. An alert whose attempts keep
  being interrupted stops after 5, like any other failure (`gave up: 5 attempts were
  interrupted`). Before 2026-12-07 one pass saved all its results at the end, so a stop
  mid-pass re-sent everything already sent in that pass. A second pass running at the same time
  waited 5 s on the database lock, then gave up silently (measured against the old code).
- Hovering a sent channel on the dashboard shows the provider's receipt (for example
  `telegram message_id 77`, or for email that the server *accepted* the message; acceptance is
  not proof it reached the inbox).

## 6. Acknowledge

Dashboard → **Notifications** → *Acknowledge* or *Acknowledge all*. The nav badge counts unread
alerts and takes the colour of the most severe one. From the CLI:
```powershell
uv run nexus notify list
```
```powershell
uv run nexus notify ack --id 12
```
```powershell
uv run nexus notify ack --all
```
Acknowledging cancels sends still pending for that alert. A new event of the same kind alerts
again.
