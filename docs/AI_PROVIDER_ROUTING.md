# NEXUS AI — AI Provider Strategy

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

## 4. Local model constraints

RTX A2000 Laptop: 4 GB VRAM, ~1.6 GB already used by the desktop at audit time → ~2.4 GB headroom.
`qwen3:4b` (2.5 GB) will partially spill to CPU while the 3D dashboard is open. Plan:
- Benchmark `qwen3:4b` vs a 3B coder model (e.g. a Qwen coder 3B quant) on a fixed task set
  (bug explanation, patch for fixture bugs, JSON-format compliance) — measure tokens/s, pass rate.
- Router pauses local inference when VRAM free < 600 MB or the dashboard reports GPU pressure.
- Only one local inference at a time.

## 5. Secret hygiene for prompts

Before any cloud call: run the redaction filter and a gitleaks-style pattern scan on the prompt; drop
files matching `.env*`, `*.pem`, `id_*`, credential JSON. Private repositories default to Ollama-only
until the owner opts a repository into cloud analysis.
