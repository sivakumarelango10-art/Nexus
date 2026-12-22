"""NEXUS looking after itself: updates and its own problems. Every POST needs the token."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from nexus.maintenance import Maintenance, MaintenanceError
from nexus.updater import UpdateError, Updater


class InstallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    confirm: Literal[True]


class DismissIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=5, max_length=300)


def self_care_router(updater: Updater, maintenance: Maintenance,
                     require_token: Callable[[str | None], None]) -> APIRouter:
    router = APIRouter(prefix="/api/self-care")
    checking = asyncio.Lock()

    def overview() -> dict[str, Any]:
        return {"update": updater.overview(), "repair": maintenance.overview()}

    @router.get("")
    def self_care() -> dict[str, Any]:
        """The installed version, the last check for a newer one, recent updates with their
        steps, and problems NEXUS recorded in itself."""
        return overview()

    @router.post("/check")
    async def check(x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Ask GitHub for a newer version (read-only) and read new problems from the log.
        Works during emergency STOP, because it changes nothing."""
        require_token(x_nexus_token)
        if checking.locked():
            raise HTTPException(409, "a check is already running")
        async with checking:
            await asyncio.to_thread(maintenance.collect)
            try:
                await updater.check()
            except UpdateError as exc:
                raise HTTPException(502, str(exc)) from None
        return await asyncio.to_thread(overview)

    @router.post("/updates")
    def install(body: InstallIn, x_nexus_token: str | None = Header(default=None)
                ) -> dict[str, Any]:
        """Install exactly the version the last check found ready. It is tested in a separate
        copy first and rolled back on failure. 409 with the reasons when it cannot start."""
        require_token(x_nexus_token)
        try:
            return {"update_id": updater.start(body.sha, requested_by="dashboard")}
        except UpdateError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/problems/{problem_id}/repair")
    def repair(problem_id: int, x_nexus_token: str | None = Header(default=None)
               ) -> dict[str, Any]:
        """Prepare a fix for one problem in an isolated copy. Nothing is pushed without a
        separate approval. 409 when a rule, policy or emergency STOP refuses."""
        require_token(x_nexus_token)
        try:
            return maintenance.prepare_fix(problem_id, requested_by="dashboard")
        except MaintenanceError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/problems/{problem_id}/dismiss")
    def dismiss(problem_id: int, body: DismissIn,
                x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Hide a problem until it happens again (reason required)."""
        require_token(x_nexus_token)
        try:
            maintenance.dismiss(problem_id, body.reason, by="dashboard")
        except MaintenanceError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"dismissed": problem_id}

    return router
