# Web research

Chat can look something up on the web and show where each statement comes from. It does this only
when you ask: tick **Search the web** under the message box, or write "search the web for …",
"look this up online" or similar.

Code: `backend/nexus/research/`. Tests: `tests/unit/test_research.py`, `apps/dashboard/e2e/chat.spec.ts`.

## 1. Setup

Package, advisory and page lookups need no key. General web search uses Tavily and needs a key
from your Tavily account. Their free plan had 1,000 searches a month without a card on 2026-12-22.

```powershell
uv run nexus keys set TAVILY_API_KEY
```

The key is stored in Windows Credential Manager and never reaches the browser or a log. A key you
add or remove counts at once. Without it, answers still use the other sources and say what is missing.

## 2. Where the facts come from

| Source | Used for | Needs a key |
|---|---|---|
| OSV | A CVE, GHSA or PYSEC number in your message; known vulnerabilities of a package version | no |
| PyPI, npm | Latest version, license, required Python or Node, deprecation | no |
| A page you link | What that page says (up to 3 links) | no |
| Tavily | Everything else: up to 2 searches per question | yes |

A model reads your question and names the packages and search words. It cannot name a web address:
the services are fixed in the code, and only links **you** wrote are opened.

## 3. Reading an answer

- `[1]` in the text opens the source. **What it says** shows the passage NEXUS read, stored with the
  answer, so you can still check it when the page has changed.
- A number that matches no source is removed. If the answer names no source at all, the page says so.
- "read, not used in the answer" marks a source the answer does not cite.
- The model is told to report disagreement between sources, to prefer advisory databases and
  package registries over pages, and to mark its own conclusions. It can still be wrong: open the
  source before you act on it.

## 4. What leaves this PC

| Receiver | Gets |
|---|---|
| Groq or Gemini | your question, as for every general question, and the text of the sources |
| Tavily | the search words. Their privacy policy says queries may be used to improve results |
| OSV, PyPI, npm | the name and version of a package, or an advisory number |
| A site you link | a normal page request from your internet address |

- A **private conversation never uses the web** ([what makes one private](AGENT_CHAT.md)).
- The search words come from a model, so they are checked again: words that name, or sound like, a
  private repository are dropped.
- NEXUS cannot recognise private details you describe in your own words. Tick **Keep on this PC**.
- The audit log records how many lookups ran, never what was asked.

## 5. Protection

| Risk | Rule |
|---|---|
| A page tries to give NEXUS orders | Page text is quoted data; text hidden from visitors is removed where recognised; an answer can never start work |
| An address points into your network | https on the standard port only; every address the name resolves to must be public; the connection goes to exactly that address; each redirect is checked again |
| Huge or endless pages | Size limit, also after unpacking; 12 s per request (20 s for search), 30 s for all |
| Links in answers | Only stored https addresses of sources become links |
| Cost | `NEXUS_RESEARCH_DAILY_SEARCHES`, 30 a day by default |

Emergency STOP and autonomy mode 1 keep the web off; chat still answers, without it.
`NEXUS_RESEARCH=false` switches it off for good.

## 6. Not built

- Pages that need JavaScript or a sign-in cannot be read.
- Agents do not use the web during repairs. A dependency finding already names the fixed version
  when the scanner knows it.
- NVD and GitHub issue search are not used; OSV already includes GitHub's advisories.
