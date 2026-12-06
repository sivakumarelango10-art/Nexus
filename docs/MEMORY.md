# Long-term memory

NEXUS keeps what it learns about each repository so the next goal starts from it. The memory is
local: entries live in SQLite (`memory_entries`), and embeddings come from Ollama
(`nomic-embed-text`). There is no paid service and no external vector database. The code is in
`backend/nexus/memory/`, the tests in `tests/unit/test_memory.py`.

## 1. What is remembered

| Kind | Recorded by | From |
|---|---|---|
| `architecture` | documentation agent | the architect's profile: summary, languages, frameworks, package managers, CI. One current value per repository |
| `bug` | documentation agent | open scan findings that are actionable (`confirmed` or `probable`; smells and info are not bugs): tool, rule, severity, place |
| `fix` | documentation agent | a patch that passed verification: what was changed and how big |
| `failed_fix` | documentation agent | a patch that failed verification or could not be applied, with the reason |
| `execution` | documentation agent | each goal's outcome: review verdict, failed checks, repair result |
| `policy` | documentation agent | the repository's effective autonomy policy when the goal ran. One current value per repository |
| `instruction` | a person only | rules such as "keep `calc.add` backwards compatible" |
| `decision` | a person only | technology decisions |

Agents cannot record instructions or decisions. Memory is context for the agents. It never
changes policy: what a repair may do is decided only by `core/policy` (`docs/AUTONOMY.md`).
A `policy` entry is only a record of what the policy was.

## 2. How the agents use it

- **Research** recalls the repository's memory for the goal and puts it in its brief. The
  person's instructions come first, then the entries most relevant to the open findings, or for a
  repair, to the finding being repaired.
- **Developer** receives the earlier failed fixes for the same finding, prefixed "Earlier fixes
  for this finding that failed (do not repeat them)". This is tested end to end: a failed repair
  goal is followed by a second goal, and the developer's prompt contains the first goal's failure
  (`test_failed_fixes_are_remembered_and_briefed_to_the_next_developer`).
- **Documentation** records what the goal established at its end.

## 3. Guarantees

| Requirement | How |
|---|---|
| Provenance | `source` (`agent:documentation`, `user:cli`, `user:dashboard`, `user:correction`), `source_ref` (`goal:12`, `memory:4`), and `sources` with every later goal that saw the same fact |
| Timestamps | `created_at`, `updated_at` (last seen), `last_used_at` with `use_count` (recall) |
| Deduplication | `content_hash` over kind + repository + normalised text (unique). A repeat bumps `seen_count`. Near-identical text (cosine ≥ 0.97, same repository and kind) is folded too |
| Secret exclusion | Text matching any secret-scanner rule, the redaction patterns, or a URL with a real password is **refused**, not redacted. Documentation placeholders (`user:password@localhost`, `${VAR}`) are allowed. A refusal is audited without the text |
| Correction | `correct` stores the person's text as a new approved entry. The old entry gets `superseded_by` and the reason, and recall never returns it. Audited |
| Deletion | `forget` deletes the row. The audit log keeps only id, kind, repository, hash and reason. `forget --repo` removes a repository's memory |
| Single-valued facts | A new `architecture` or `policy` supersedes the previous one. If the value goes back to an earlier one, that entry becomes current again |
| Privacy | Recall for a repository sees only that repository's entries and global ones. A private repository's text never reaches another repository's prompts |

## 4. Ranking

Recall ranks the current entries and explains each score (`reasons`):

```
score = 0.6 × similarity + 0.15 × recency + 0.15 × scope + 0.1 × kind weight
```

- **similarity**: cosine of the `nomic-embed-text` vectors, with `search_query:` and
  `search_document:` prefixes. When an entry or the query has no vector (Ollama down, model
  changed), word overlap is used instead and the result says `method: lexical`.
- **recency**: halves every 90 days since the entry was last seen.
- **scope**: 1 for the repository asked about, 0.5 for global entries.
- **kind weight**: instructions 1.0, policy and failed fixes 0.9, fixes 0.85, bugs and decisions
  0.8, architecture 0.75, execution 0.6. Approved entries get +0.1, up to 1.0.

Measured on this machine: `nomic-embed-text` gives 768-dimension vectors. "prisma client version
mismatch" scored 0.873 against a paraphrase and 0.559 against an unrelated sentence.

If Ollama is unreachable, the embedder backs off for 60 s, so recall does not stall, and entries
are stored without vectors. `nexus memory reindex` embeds them later.

## 5. Using it

```powershell
uv run nexus memory stats
```
```powershell
uv run nexus memory search "prisma generate" --repo theervu-ai
```
```powershell
uv run nexus memory list --repo storeside --kind bug
```
```powershell
uv run nexus memory add --kind instruction --repo qraftly --text "Never change the public API."
```
```powershell
uv run nexus memory correct 12 --text "Uses Prisma 7 with CLI 8 rc" --reason "CLI is 8 rc"
```
```powershell
uv run nexus memory forget 12 --reason "no longer true"
```
```powershell
uv run nexus memory reindex
```

API:

| Method | Path | |
|---|---|---|
| GET | `/api/memory?q=&repository=&kind=&limit=` | search (with `q`, ranked with reasons) or list |
| GET | `/api/memory/stats` | counts by kind and repository, embedded or not |
| POST | `/api/memory` | `{kind, content, title?, repository?}`; needs the token; stored as approved, from a person |
| POST | `/api/memory/{id}/correct` | `{content, reason}`; needs the token |
| POST | `/api/memory/{id}/forget` | `{reason}`; needs the token |

Settings: `NEXUS_MEMORY_EMBEDDINGS=off` switches embeddings off (lexical recall only), and
`NEXUS_MEMORY_EMBED_MODEL` selects another Ollama embedding model. After changing the model, run
`reindex`.
