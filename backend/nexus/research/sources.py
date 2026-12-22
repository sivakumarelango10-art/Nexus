"""Where facts come from: OSV (security advisories), PyPI and npm (packages), a page the owner
linked, and Tavily (general web search, only with the owner's key).

The addresses of the services are fixed here. A model may name a package or an advisory, whose
form is checked before it becomes part of an address; it can never name a server."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from nexus.redaction import redact
from nexus.research.pages import page_text, passages
from nexus.research.web import WebClient, WebError, check_url

Kind = Literal["advisory", "package", "page", "search"]
Ecosystem = Literal["PyPI", "npm"]

MAX_JSON = 4_000_000
MAX_PAGE = 1_500_000
MAX_TEXT = 1500  # characters of one source the model sees
_PYPI = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
_NPM = re.compile(r"(?:@[a-z0-9~-][a-z0-9._~-]{0,99}/)?[a-z0-9~-][a-z0-9._~-]{0,99}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_!-]{0,39}")
ADVISORY = re.compile(r"\b(?:CVE-\d{4}-\d{4,7}|GHSA(?:-[23456789cfghjmpqrvwx]{4}){3}"
                      r"|PYSEC-\d{4}-\d{1,6})\b", re.I)


@dataclass(frozen=True)
class Evidence:
    kind: Kind
    title: str
    url: str
    text: str
    date: str | None = None

    @property
    def site(self) -> str:
        return check_url(self.url).host.removeprefix("www.")


@dataclass(frozen=True)
class Package:
    ecosystem: Ecosystem
    name: str
    version: str | None = None

    @classmethod
    def parse(cls, value: Any) -> Package | None:
        """A package as a model wrote it, or None when it is not a possible package."""
        if not isinstance(value, dict):
            return None
        eco = {"pypi": "PyPI", "python": "PyPI", "npm": "npm", "node": "npm"}.get(
            str(value.get("ecosystem") or "").lower())
        name, version = str(value.get("name") or "").strip(), str(value.get("version") or "")
        version = version.strip().removeprefix("v")
        if eco == "PyPI" and _PYPI.fullmatch(name):
            return cls("PyPI", name, version if _VERSION.fullmatch(version) else None)
        if eco == "npm" and _NPM.fullmatch(name):
            return cls("npm", name, version if _VERSION.fullmatch(version) else None)
        return None


def _clean(value: object, limit: int) -> str:
    return redact(" ".join(str(value or "").split()))[:limit]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


# ------------------------------------------------------------------ advisories
def _advisory_id(value: str) -> str:
    """GHSA ids are lower case after the prefix; the service is strict about it."""
    return "GHSA" + value[4:].lower() if value[:4].upper() == "GHSA" else value.upper()


def _describe(vuln: dict[str, Any]) -> Evidence:
    vid = _clean(vuln.get("id"), 60)
    aliases = ", ".join(_clean(a, 40) for a in _list(vuln.get("aliases"))[:4])
    severity = _clean(_dict(vuln.get("database_specific")).get("severity"), 20) or ", ".join(
        _clean(_dict(s).get("score"), 60) for s in _list(vuln.get("severity"))[:1])
    ranges = []
    for item in _list(vuln.get("affected")):
        package = _dict(_dict(item).get("package"))
        for r in _list(_dict(item).get("ranges")):
            events = _list(_dict(r).get("events"))
            if _dict(r).get("type") == "GIT" or not package.get("name"):
                continue
            fixed = [_clean(_dict(e).get("fixed"), 40) for e in events if _dict(e).get("fixed")]
            start = [_clean(_dict(e).get("introduced"), 40) for e in events
                     if _dict(e).get("introduced")]
            since = "all versions" if start[:1] == ["0"] else f"from {', '.join(start) or '?'}"
            until = f"fixed in {', '.join(fixed)}" if fixed else "no fix listed"
            ranges.append(f"{_clean(package.get('ecosystem'), 20)} "
                          f"{_clean(package['name'], 80)}: {since}, {until}")
    text = "\n".join(line for line in (
        "WITHDRAWN: this advisory no longer applies." if vuln.get("withdrawn") else "",
        _clean(vuln.get("summary"), 200),
        f"Also known as {aliases}." if aliases else "",
        f"Severity: {severity}." if severity else "",
        "Affected: " + "; ".join(dict.fromkeys(ranges[:6])) + "." if ranges else "",
        _clean(vuln.get("details"), 700)) if line)
    return Evidence("advisory", f"{vid}: {_clean(vuln.get('summary'), 90) or 'security advisory'}",
                    f"https://osv.dev/vulnerability/{quote(vid, safe='')}", text[:MAX_TEXT],
                    _clean(vuln.get("published"), 10) or None)


async def advisory(web: WebClient, vid: str) -> Evidence:
    vuln = await _advisory(web, _advisory_id(vid))
    # a CVE entry often lists no packages; GitHub's entry for the same problem does
    alias = next((a for a in _list(vuln.get("aliases")) if isinstance(a, str)
                  and a.startswith("GHSA") and ADVISORY.fullmatch(a)), None)
    if not vuln.get("summary") and alias:
        with contextlib.suppress(WebError):
            vuln = await _advisory(web, alias)
    return _describe(vuln)


async def _advisory(web: WebClient, vid: str) -> dict[str, Any]:
    resp = await web.request("GET", f"https://api.osv.dev/v1/vulns/{quote(vid, safe='')}",
                             max_bytes=MAX_JSON)
    if resp.status == 404:
        raise WebError(f"has no entry for {vid}")
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    return _dict(resp.json())


async def known_advisories(web: WebClient, package: Package, version: str) -> Evidence:
    resp = await web.request("POST", "https://api.osv.dev/v1/query", max_bytes=MAX_JSON, body={
        "package": {"name": package.name, "ecosystem": package.ecosystem}, "version": version})
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    vulns = [v for v in map(_dict, _list(_dict(resp.json()).get("vulns")))
             if not v.get("withdrawn")]
    lines = [f"Advisories recorded for {package.name} {version} ({package.ecosystem}): "
             f"{len(vulns)}."]
    for v in vulns[:6]:
        described = _describe(v)
        affected = next((x for x in described.text.splitlines() if x.startswith("Affected:")), "")
        lines.append(f"- {described.title}. {affected[:220]}")
    kind = "npm" if package.ecosystem == "npm" else "PyPI"
    return Evidence(
        "advisory", f"Known vulnerabilities of {package.name} {version}",
        f"https://osv.dev/list?q={quote(package.name, safe='')}&ecosystem={kind}",
        "\n".join(lines)[:MAX_TEXT])


# ------------------------------------------------------------------ packages
async def package_facts(web: WebClient, package: Package) -> tuple[Evidence, str | None]:
    """→ (facts, latest version)."""
    return await (_pypi if package.ecosystem == "PyPI" else _npm)(web, package.name)


async def _pypi(web: WebClient, name: str) -> tuple[Evidence, str | None]:
    resp = await web.request("GET", f"https://pypi.org/pypi/{quote(name, safe='')}/json",
                             max_bytes=20_000_000)  # it lists every release
    if resp.status == 404:
        raise WebError(f"has no package {name}")
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    data = _dict(resp.json())
    info = _dict(data.get("info"))
    latest = _clean(info.get("version"), 40)
    first = _dict(next(iter(_list(data.get("urls"))), None))
    released = _clean(first.get("upload_time_iso_8601"), 10)
    lines = [f"Latest version of {name} on PyPI: {latest or 'unknown'}"
             + (f", released {released}" if released else "") + ".",
             _clean(info.get("summary"), 200),
             f"Needs Python {_clean(info.get('requires_python'), 60)}."
             if info.get("requires_python") else "",
             f"License: {_clean(info.get('license_expression') or info.get('license'), 60)}."
             if info.get("license_expression") or info.get("license") else "",
             "This version was withdrawn (yanked)." if info.get("yanked") else ""]
    return Evidence("package", f"{name} on PyPI", f"https://pypi.org/project/{quote(name)}/",
                    "\n".join(x for x in lines if x), released or None), latest or None


async def _npm(web: WebClient, name: str) -> tuple[Evidence, str | None]:
    resp = await web.request("GET", f"https://registry.npmjs.org/{name.replace('/', '%2f')}/latest",
                             max_bytes=MAX_JSON)
    if resp.status == 404:
        raise WebError(f"has no package {name}")
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    data = _dict(resp.json())
    latest = _clean(data.get("version"), 40)
    node = _clean(_dict(data.get("engines")).get("node"), 60)
    lines = [f"Latest version of {name} on npm: {latest or 'unknown'}.",
             _clean(data.get("description"), 200), f"Needs Node {node}." if node else "",
             f"License: {_clean(data.get('license'), 60)}." if data.get("license") else "",
             f"DEPRECATED: {_clean(data.get('deprecated'), 200)}" if data.get("deprecated") else ""]
    return Evidence("package", f"{name} on npm",
                    f"https://www.npmjs.com/package/{quote(name, safe='@/')}",
                    "\n".join(x for x in lines if x)), latest or None


# ------------------------------------------------------------------ pages and search
async def read_page(web: WebClient, address: str, question: str) -> Evidence:
    """A page whose address the owner wrote in the message."""
    resp = await web.request("GET", address, max_bytes=MAX_PAGE, follow=True, cut=True,
                             types=("text/html", "application/xhtml+xml", "text/plain",
                                    "text/markdown", "application/json"),
                             headers={"Accept": "text/html,text/plain;q=0.9,*/*;q=0.1"})
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    title, text = (page_text(resp.text()) if "html" in resp.content_type.lower()
                   else ("", resp.text()))
    if not text.strip():
        raise WebError("has no readable text (it may need JavaScript or a sign-in)")
    return Evidence("page", _clean(title, 120) or check_url(resp.url).host, resp.url,
                    redact(passages(text, question, 2 * MAX_TEXT)))


async def web_search(web: WebClient, key: str, query: str, limit: int = 5) -> list[Evidence]:
    resp = await web.request("POST", "https://api.tavily.com/search", max_bytes=MAX_JSON,
                             timeout_s=20, headers={"Authorization": f"Bearer {key}"}, body={
                                 "query": query, "search_depth": "basic", "max_results": limit,
                                 "include_answer": False, "include_raw_content": False})
    if resp.status in (401, 403):
        raise WebError("did not accept the API key. Store it again with: "
                       "uv run nexus keys set TAVILY_API_KEY")
    if resp.status in (429, 432, 433):
        raise WebError("has reached the limit of your plan or is busy")
    if resp.status != 200:
        raise WebError(f"answered with an error (HTTP {resp.status})")
    out = []
    for item in map(_dict, _list(_dict(resp.json()).get("results"))[:limit]):
        try:
            url = str(check_url(str(item.get("url") or "")))
        except WebError:
            continue  # shown as a link later, so only plain public addresses are kept
        text = _clean(item.get("content"), MAX_TEXT)
        if text:
            out.append(Evidence("search", _clean(item.get("title"), 120) or url[:120], url, text,
                                _clean(item.get("published_date"), 30) or None))
    return out
