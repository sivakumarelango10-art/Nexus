"""One guarded HTTPS request. It reaches public internet servers only, never this PC or its
network, and reads a limited amount.

- https on port 443, a real host name, no credentials in the address.
- Every address the name resolves to must be public. The connection then goes to exactly that
  address, so a name that resolves differently a moment later (DNS rebinding) gains nothing.
- Each redirect is checked again from the start.
- A new connection per request: a pool would reuse a connection by address, and so skip the
  certificate check for a second name at the same address.
- No cookies, no proxy or credentials from the environment."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("nexus.research")

MAX_URL = 2000
MAX_REDIRECTS = 4
USER_AGENT = "Mozilla/5.0 (compatible; research-reader/1.0)"
_LOCAL_NAMES = (".local", ".localhost", ".internal", ".intranet", ".lan", ".home", ".corp",
                ".home.arpa", ".onion", ".test", ".invalid")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

Resolver = Callable[[str], Awaitable[list[str]]]


class WebError(Exception):
    """The page could not be read. The message is safe to show to the owner."""


@dataclass(frozen=True)
class Response:
    url: str
    status: int
    content_type: str
    body: bytes
    truncated: bool = False

    def text(self) -> str:
        found = re.search(r"charset=[\"']?([\w-]+)", self.content_type, re.I)
        try:
            return self.body.decode(found.group(1) if found else "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError:
            raise WebError("sent an answer NEXUS does not understand") from None


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def is_public(address: str) -> bool:
    """A public unicast address. Addresses that carry another one inside are judged by it."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public(str(ip.ipv4_mapped))
        if ip.sixtofour is not None or ip.teredo is not None:
            return False
        if ip in _NAT64:
            return is_public(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def check_url(address: str) -> httpx.URL:
    if len(address) > MAX_URL:
        raise WebError("the address is too long")
    try:
        url = httpx.URL(address)
    except (httpx.InvalidURL, ValueError, TypeError):
        raise WebError("this is not a valid web address") from None
    if url.scheme != "https":
        raise WebError("only https addresses are read")
    if url.userinfo:
        raise WebError("the address contains a user name or password")
    if url.port not in (None, 443):
        raise WebError("only the standard https port is used")
    host = url.raw_host.decode("ascii", errors="replace").rstrip(".").lower()
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise WebError("addresses made of numbers are not read")
    # a last label without a letter is a number in disguise ("127.1", "0x7f.1")
    if host.endswith(_LOCAL_NAMES) or not re.fullmatch(
            r"(?:[a-z0-9_-]{1,63}\.)+(?:xn--[a-z0-9-]+|[a-z]{2,63})", host):
        raise WebError("this is not a public web site")
    return url


@dataclass(frozen=True)
class WebClient:
    resolver: Resolver = _resolve
    transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = field(
        default=None, repr=False)

    async def request(self, method: str, address: str, *, max_bytes: int, timeout_s: float = 12,
                      types: tuple[str, ...] = ("application/json",), body: Any = None,
                      headers: dict[str, str] | None = None, follow: bool = False,
                      cut: bool = False) -> Response:
        """`follow`: allow checked redirects (never for requests that carry a key). `cut`: keep
        the first `max_bytes` of a longer answer instead of refusing it."""
        try:
            async with asyncio.timeout(timeout_s):
                for _hop in range(MAX_REDIRECTS + 1):
                    url = check_url(address)
                    out = await self._once(method, url, max_bytes, types, body, headers or {}, cut)
                    if isinstance(out, Response):
                        return out
                    if not follow:
                        raise WebError("answered with an unexpected redirect")
                    address = str(url.join(out))
                raise WebError("redirected too many times")
        except TimeoutError:
            raise WebError("took too long to answer") from None
        except (httpx.HTTPError, httpx.InvalidURL, OSError, zlib.error) as exc:
            log.info("web request failed: %s", exc.__class__.__name__)
            raise WebError("could not be reached") from None

    async def _once(self, method: str, url: httpx.URL, max_bytes: int, types: tuple[str, ...],
                    body: Any, headers: dict[str, str], cut: bool) -> Response | str:
        """The answer, or the address it redirects to."""
        host = url.raw_host.decode("ascii").rstrip(".")
        addresses = await self.resolver(host)
        if not addresses or not all(is_public(a) for a in addresses):
            raise WebError("this is not a public web site")
        address = next((a for a in addresses if ":" not in a), addresses[0])
        transport = self.transport_factory() if self.transport_factory else None
        async with (
            httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                              timeout=10) as http,
            http.stream(method, url.copy_with(host=address), json=body, headers={
                "User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **headers, "Host": host},
                extensions={"sni_hostname": host}) as resp,
        ):
            if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                return resp.headers["location"]
            kind = resp.headers.get("content-type", "")
            if resp.status_code == 200 and not kind.lower().startswith(types):
                raise WebError("is not a kind of page NEXUS can read")
            data, truncated = await _read(resp, max_bytes)
            if truncated and not cut:
                raise WebError("sent more data than NEXUS accepts")
            return Response(str(url), resp.status_code, kind, data, truncated)


async def _read(resp: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """At most `limit` bytes, also after unpacking: a small file cannot grow without bound."""
    encoding = resp.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "", "gzip"):
        raise WebError("is packed in a way NEXUS does not read")
    unpack = zlib.decompressobj(wbits=31) if encoding == "gzip" else None
    out = bytearray()
    async for chunk in resp.aiter_raw():
        out += unpack.decompress(chunk, limit + 1 - len(out)) if unpack else chunk
        if len(out) > limit:
            return bytes(out[:limit]), True
    return bytes(out), False
