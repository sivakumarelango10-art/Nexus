"""The live stream sends a sign of life while nothing changes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute

from nexus.api import app as api
from tests.unit.test_integrations_api import make


class _Connected:
    async def is_disconnected(self) -> bool:
        return False


def test_quiet_stream_sends_pings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path)
    monkeypatch.setattr(api, "build_state", lambda *_: {"stop": True})
    waits: list[float] = []

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(api.asyncio, "sleep", no_wait)
    app = api.create_app(settings, db)
    route = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/api/events")

    async def first(count: int) -> list[Any]:
        response = await route.endpoint(_Connected())
        stream = response.body_iterator
        return [await anext(stream) for _ in range(count)]

    events = asyncio.run(first(3))
    assert events[0] == 'event: state\ndata: {"stop": true}\n\n'
    # an event the browser can see; EventSource hides comments from the page
    assert events[1] == events[2] == "event: ping\ndata: {}\n\n"
    assert sum(waits) == 20  # one about every 10 s, well inside the page's 25 s limit
