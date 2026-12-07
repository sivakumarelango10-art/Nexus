# NEXUS AI — AI provider routing

How NEXUS chooses between Gemini, Groq and the local Ollama, what it does when one fails, and
how to configure each. Keys and quota policy: sections 2 and 6. Settings: [CONFIGURATION](CONFIGURATION.md).

_Research date: 2026-12-06. Free-tier numbers change often; the router must read live limits/429s
rather than trust constants in code._

## 1. Verified facts that shape the design

- **Gemini rate limits are applied per Google Cloud project, not per API key**, and daily quotas reset at
  midnight Pacific time. Ten keys inside one project share one quota. Exact per-model free limits are
  shown in Google AI Studio and differ by model; preview/experimental models are more restricted.
  ([rate limits](https://ai.google.dev/gemini-api/docs/rate-limits), [pricing](https://ai.google.dev/gemini-api/docs/pricing))
- Third-party reports conflict on which Gemini models remain on the free tier (Pro availability has
  changed during 2026; some report 2.5-series shutdowns). → Model list is discovered at runtime via
  the models endpoint, never hard-coded.
- **Groq rate limits apply at the organization level and per model**; exceeding returns HTTP 429, not a
  charge, on the free plan. Exact limits are in the console's limits page.
  ([rate limits](https://console.groq.com/docs/rate-limits))
- **Ollama** 0.40.19 is running locally at `127.0.0.1:11434` with `qwen3:4b`, `syllora-qwen`
  (2.5 GB) and `nomic-embed-text` (verified 2026-12-06).

## 2. Policy on the 10 + 5 key slots

Slots map to **distinct, legitimately separate projects/organizations** only. The quota manager tracks
usage per *quota owner* (project/org), not per key. If several keys share an owner they are one
budget. On 429 the router backs off or falls back to another *provider* — it never cycles keys to evade
a limit. This is enforced in code and covered by tests in Phase 3.

**Correction (2026-12-06, master audit).** Until this date the code cooled down only the *quota group*
that returned 429 and then tried the provider's next declared group. With 10 Gemini and 5 Groq groups
declared in `.env`, that amounted to rotating projects/accounts on a rate limit, contradicting the rule
above. The default is now `NEXUS_AI_QUOTA_SCOPE=provider`: a 429 pauses **every** key of that provider
for the `Retry-After` period and the request moves to the next provider or local Ollama. Additional
groups remain useful only as standby for outages (5xx, network errors, a revoked key). Setting
`NEXUS_AI_QUOTA_SCOPE=group` is an explicit operator opt-in for genuinely separate entitlements
(for example separately billed organisations), and complying with each provider's terms is then the
operator's responsibility. Tests: `tests/unit/test_ai_router.py`.

## 3. Router design (Phase 3)

```
AIRequest(task_type, complexity, context_tokens, privacy: public|private|secret_adjacent, max_latency_ms)
    → task_classifier → candidate models (capability registry)
    → filter: privacy (private code → Ollama unless owner allows cloud), context window, health
    → rank: quota headroom, measured latency, measured success rate on our benchmark
    → call with timeout + bounded retry → record ai_provider_usage
    → on failure: next candidate (different provider) → finally queue for later
```

Common interface: `generate(request)`, `health_check()`, `get_usage()` — one adapter per provider,
using the official SDKs (`google-genai` for Gemini, `groq` for Groq, Ollama REST API).

Default task mapping (to be confirmed by benchmark):

| Task | First choice | Fallback |
|---|---|---|
| Architecture, long-context analysis, hard debugging | Gemini (largest free model available) | Groq large model |
| Fast review, error explanation, test drafts, docs | Groq | Gemini Flash-class |
| Private code, offline, classification, embeddings | Ollama (`qwen3:4b`, `nomic-embed-text`) | queue |

## 4. Failure handling (implemented 2026-12-07, `ai/router.py`, `tests/unit/test_ai_hybrid.py`)

| Situation | What the router does |
|---|---|
| HTTP 429 with `Retry-After` | Pauses the provider (or group, see §2) for exactly that long, then moves to the next provider. |
| HTTP 429 without `Retry-After` | Exponential backoff per provider: 60 s, 120 s, 240 s … capped at 900 s; reset by a success. |
| Repeated errors (5xx, timeouts, network) | Per-group **circuit breaker**: after `NEXUS_AI_BREAKER_THRESHOLD` (3) consecutive failures the group is skipped for `NEXUS_AI_BREAKER_COOLDOWN_S` (120 s), doubling on each re-open up to 900 s. After the cooldown one trial call is let through (half-open); a success closes it. |
| Model discovery fails (provider unreachable) | Recorded as an attempt with model `?`, so the error names the provider instead of "tried: none". |
| Every candidate failed | `RoutingFailure` listing each attempt. `nexus ai ask` prints it and exits 1; a job retries later. |
| Private request and Ollama is down | Fails. Private code never falls back to a cloud model unless the repository is in `NEXUS_CLOUD_AI_ALLOWED_REPOS`. |

`uv run nexus ai status` (and the dashboard's AI providers page) shows each provider's state,
cooldown and breaker state (`closed`, `open`, `half-open`).

Verified live on 2026-12-07:
- local `qwen3:4b` answered in 86.9 s; Groq `gpt-oss-120b` in 899 ms.
- With Ollama made unreachable, a public request fell back to Groq in 1,198 ms, and a private
  request failed cleanly with exit code 1.

## 4a. Local model limits

RTX A2000 Laptop: 4 GB VRAM, about 1.6 GB already used by the desktop at audit time.
`qwen3:4b` (2.5 GB) partly spills to the CPU while the 3D dashboard is open.

- **One local inference at a time:** `NEXUS_OLLAMA_MAX_PARALLEL` (default 1) is a per-server
  semaphore. Agents running in parallel queue for the GPU instead of loading models side by side.
- **Context size:** `NEXUS_OLLAMA_NUM_CTX` (default 8192, clamped to 2048–32768) bounds memory
  per request.
- **Reasoning text:** `<think>…</think>` blocks from reasoning models are stripped before the
  answer is used.
- **Not implemented:** pausing local inference on low free VRAM. The router does not read GPU
  memory; the semaphore and context cap are the limits in force.

## 5. Secret hygiene for prompts

Before any cloud call: run the redaction filter and a gitleaks-style pattern scan on the prompt; drop
files matching `.env*`, `*.pem`, `id_*`, credential JSON. Private repositories default to Ollama-only
until the owner opts a repository into cloud analysis.

## 6. Configuring providers

1. Gemini / Groq keys are optional; without them everything runs on Ollama. Store keys in
   Windows Credential Manager, not in files:
   ```powershell
   uv run nexus keys set GEMINI_API_KEY_01
   ```
   `uv run nexus keys list` shows only whether each slot is set.
2. Each key slot can name its quota owner (`GEMINI_QUOTA_GROUP_01=project-a`). Slots with the same
   group share one budget. Keep `NEXUS_AI_QUOTA_SCOPE=provider` unless the owner has verified
   that the groups are separately entitled (§2).
3. Local: install Ollama, then `ollama pull qwen3:4b` and `ollama pull nomic-embed-text`.
   `OLLAMA_BASE_URL` defaults to `http://127.0.0.1:11434`.
4. Check with `uv run nexus ai status`, then try `uv run nexus ai ask "hello" --public` (without `--public` the request is private and stays on Ollama).
