import httpx
import pytest

from nexus.github.client import GitHubError, RateLimitExhausted, ReadOnlyViolation
from tests.conftest import FakeGitHub, repo_json

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "post"])
async def test_write_methods_are_refused(method: str) -> None:
    fake = FakeGitHub(repos=[])
    async with fake.client() as client:
        with pytest.raises(ReadOnlyViolation):
            await client.request(method, "/repos/x/y")
    assert fake.requests == []  # nothing was sent


async def test_pagination_follows_link_header() -> None:
    fake = FakeGitHub(repos=[repo_json(f"r{i}", rid=i) for i in range(1, 6)], page_size=2)
    async with fake.client() as client:
        items = await client.paginate("/user/repos")
    assert [i["name"] for i in items] == ["r1", "r2", "r3", "r4", "r5"]
    assert client.calls == 3


async def test_count_uses_last_link() -> None:
    fake = FakeGitHub(repos=[])
    async with fake.client() as client:
        assert await client.count("/repos/o/r/branches") == 4


async def test_retries_transient_5xx() -> None:
    fake = FakeGitHub(repos=[], fail_once={"/user": 2})
    async with fake.client() as client:
        assert await client.authenticated_login() == "sivakumarelango10-art"
    assert len(fake.requests) == 3


async def test_primary_rate_limit_raises() -> None:
    fake = FakeGitHub(repos=[], remaining=1)
    async with fake.client() as client:
        await client.get_json("/rate_limit")  # consumes the last call
        with pytest.raises(RateLimitExhausted):
            await client.get_json("/user")


async def test_rate_headers_tracked() -> None:
    fake = FakeGitHub(repos=[], remaining=100)
    async with fake.client() as client:
        await client.get_json("/rate_limit")
    assert client.rate.remaining == 99
    assert client.rate.limit == 5000


async def test_http_error_raises_github_error() -> None:
    fake = FakeGitHub(repos=[])
    async with fake.client() as client:
        with pytest.raises(GitHubError) as info:
            await client.get_json("/nope")
    assert info.value.status == 404


async def test_network_error_retried_then_raised() -> None:
    attempts = 0

    def boom(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("down", request=request)

    fake = FakeGitHub(repos=[])
    client = fake.client()
    client._http._transport = httpx.MockTransport(boom)  # noqa: SLF001 - test hook
    with pytest.raises(GitHubError, match="network error"):
        await client.get_json("/user")
    await client.aclose()
    assert attempts == 3


async def test_anonymous_client_sends_no_authorization() -> None:
    fake = FakeGitHub(repos=[])
    async with fake.client(authenticated=False) as client:
        assert await client.authenticated_login() is None
        await client.get_json("/rate_limit")
    assert all("authorization" not in r.headers for r in fake.requests)
