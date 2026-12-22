# Voice

On the **Chat** page you can speak a message instead of typing it, and have answers read aloud.
Speech uses [Sarvam AI](https://www.sarvam.ai), a paid cloud service. Without a Sarvam key, typing
works as before and answers can still be read aloud by a Windows voice.

Code: `backend/nexus/voice/`, `backend/nexus/api/routes/voice.py`,
`apps/dashboard/src/app/chat/use-recorder.ts` and `use-speaker.ts`.
Tests: `tests/unit/test_voice.py`, `apps/dashboard/tests/voice.test.ts`,
`apps/dashboard/e2e/voice.spec.ts`. All of them use a fake Sarvam.

## 1. Set it up

Store the key yourself, in the NEXUS folder. The input is hidden, and the key goes to Windows
Credential Manager:

```powershell
uv run nexus keys set SARVAM_API_KEY
```

It works at once; no restart is needed. `uv run nexus keys list` shows whether it is stored, never
the key. The browser never receives it.

## 2. Use it

- **Speak:** press the microphone, talk for up to 30 seconds, press **Done**. Your words appear in
  the message box. Check them, then send. Nothing is sent by itself. Press the microphone again to
  add more.
- **Listen:** press **Read aloud** under an answer, or tick **Read answers aloud** to hear every
  new one. Starting the microphone stops the reading.
- The language is recognised automatically. Answers are read in Bengali, English, Gujarati, Hindi,
  Kannada, Malayalam, Marathi (with the Hindi voice), Odia, Punjabi, Tamil or Telugu, chosen by the
  script they are written in.

The microphone works on `localhost` and over HTTPS (the Tailscale address), as browsers require.

## 3. What leaves this PC

| | Sent to Sarvam? |
|---|---|
| Your recording, in a general conversation | yes |
| A general answer you have read aloud | yes |
| Your recording, in a private conversation or with a private repository selected | never, the microphone is off |
| A private answer, or records listed without a model | never, a voice installed on this PC reads it |
| Names of your public repositories, to help spelling | yes |
| Names of your private repositories as spelling help | never |

The server enforces these rules, not only the page.

- **What NEXUS cannot prevent:** if you say the name of a private repository in a general
  conversation, Sarvam hears it before NEXUS can check. NEXUS then compares your words with your
  private repository names, including misheard spellings, and keeps the conversation on this PC from
  there on. A name written in an Indian script is not recognised. For private topics, tick
  **Keep on this PC** and type.
- NEXUS holds recordings and spoken audio in memory only, never on disk. The audit log records that
  voice was used, how much and with which model, never the words.
- Sarvam's documents contradict each other on training (checked 2026-12-22): its
  [EULA](https://www.sarvam.ai/eula) says your content is used only if you opt in, its
  [privacy policy](https://www.sarvam.ai/privacy-policy) says it is used unless you opt out. Check
  the setting in your Sarvam account before the first use.

## 4. STOP and actions

Voice turns speech into text and text into speech, nothing else. It cannot send a message, start
work or approve anything. Like chat answers, it keeps working during emergency STOP
([AGENT_CHAT §4](AGENT_CHAT.md)).

## 5. Cost and limits

Prices from Sarvam's pricing page on 2026-12-22, without GST: speech to text ₹0.49 per minute,
`bulbul:v4-flash` ₹2 per 1,000 characters. A typical answer of 1,000 characters costs about ₹2 to
hear. Hearing it again soon after is free, because the last 24 parts are kept in memory. NEXUS sets
no daily limit of its own; your prepaid Sarvam credit is the limit.

| Setting | Default | |
|---|---|---|
| `NEXUS_VOICE_MODEL` | `bulbul:v4-flash` | or `bulbul:v3` (₹3 per 1,000 characters) |
| `NEXUS_VOICE_SPEAKER` | `simran_en_customer` | must belong to the model, e.g. `shubh` for `bulbul:v3` |

## 6. When something goes wrong

| Message | Do this |
|---|---|
| Voice needs your Sarvam key | Section 1 |
| Sarvam did not accept the API key | Store it again |
| The Sarvam credit is used up | Top it up. Meanwhile the Windows voice reads answers |
| The browser blocked the microphone | Allow it for the page in the address bar |
| No Tamil voice is installed on this PC | Windows Settings, Time & language, Speech, Add voices. Needed only for private answers, or without a key |

Sarvam is called with one request per recording and per spoken part. Live word-by-word transcription
and hands-free conversation are not built.
