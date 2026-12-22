"""The agent runtime: runs ready tasks concurrently, each by the agent that owns its role.

Concurrency is real: up to `concurrency` tasks run at once as asyncio tasks (blocking work such
as sandboxed scans runs in threads), limited per role so heavy roles (Docker, local AI) do not
overload the machine. Every task has a lease kept alive by a heartbeat, a timeout, a retry
budget, cooperative cancellation and an AI-call budget shared by its goal. Several runtimes
(processes) may share one database: claims are compare-and-set, and resource locks keep two
tasks that need the same managed clone apart.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from nexus import audit
from nexus.agents.messages import AnyMessage, MessageError
from nexus.agents.store import AgentStore, BudgetExceeded, ClaimedTask, TaskSpec
from nexus.ai.models import AIRequest, AIResponse
from nexus.config import Settings
from nexus.core.policy import PolicyViolation
from nexus.db.session import Database

log = logging.getLogger(__name__)
M = TypeVar("M", bound=AnyMessage)

# Default per-role concurrency: one Docker-heavy task per role, one local-AI user per role.
DEFAULT_ROLE_LIMITS = {"analyst": 1, "tester": 1, "developer": 1, "architect": 2,
                       "reviewer": 1, "research": 2, "security": 2, "devops": 2,
                       "documentation": 2, "manager": 2}


class TaskCancelled(Exception):  # noqa: N818 - a control signal
    pass


class PermanentError(RuntimeError):
    """A failure that retrying cannot fix (bad input, policy refusal)."""


NON_RETRYABLE = (PermanentError, PolicyViolation, BudgetExceeded, MessageError, ValueError)


class Agent(Protocol):
    role: str
    description: str

    async def run(self, ctx: AgentContext) -> dict[str, Any]: ...


class BudgetedRouter:
    """Wraps the AI router so every call is charged to the goal's AI-call budget first."""

    def __init__(self, inner: Any, ctx: AgentContext) -> None:
        self._inner, self._ctx = inner, ctx

    async def generate(self, request: AIRequest, repo: str | None = None) -> AIResponse:
        self._ctx.check_cancelled()
        used = await asyncio.to_thread(self._ctx.store.consume_ai_call, self._ctx.task.goal_id)
        self._ctx.ai_calls += 1
        log.debug("goal %s AI call %s", self._ctx.task.goal_id, used)
        return await self._inner.generate(request, repo)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@dataclass
class AgentContext:
    """What one task sees: its input, its goal's messages, and controlled side effects."""

    task: ClaimedTask
    store: AgentStore
    settings: Settings
    db: Database
    services: Any
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    thread_cancel: threading.Event = field(default_factory=threading.Event)
    ai_calls: int = 0
    sent: list[int] = field(default_factory=list)

    @property
    def target(self) -> str:
        if not self.task.goal_target:
            raise PermanentError("this goal has no target repository")
        return self.task.goal_target

    def cancelled(self) -> bool:
        return self.cancel_event.is_set() or self.thread_cancel.is_set()

    def check_cancelled(self) -> None:
        if self.cancelled():
            raise TaskCancelled("cancelled at a safe point")

    def send(self, message: AnyMessage, *, to: str = "*", key: str = "") -> int:
        msg_id = self.store.send(self.task.goal_id, self.task.id, self.task.role, message,
                                 recipient=to, key=key)
        self.sent.append(msg_id)
        return msg_id

    def inbox(self, cls: type[M]) -> list[M]:
        return [m for m in self.store.inbox(self.task.goal_id, self.task.role, cls.__name__)
                if isinstance(m, cls)]

    def latest(self, cls: type[M]) -> M | None:
        items = self.inbox(cls)
        return items[-1] if items else None

    def require(self, cls: type[M]) -> M:
        msg = self.latest(cls)
        if msg is None:
            raise PermanentError(f"{self.task.role}.{self.task.step} needs a {cls.__name__}")
        return msg

    def checkpoint(self, **data: Any) -> None:
        self.store.checkpoint(self.task.id, data)
        self.task.checkpoint.update(data)

    def router(self) -> Any:
        return BudgetedRouter(self.services.router(), self)

    def add_tasks(self, specs: list[TaskSpec]) -> list[int]:
        return self.store.add_chain(self.task.goal_id, specs)


AfterHook = Callable[[AgentStore, ClaimedTask, dict[str, Any]], None]
Outcome = Callable[[Any, list[Any], str], tuple[str, dict[str, Any]]]


class AgentRuntime:
    def __init__(self, settings: Settings, db: Database, agents: dict[str, Agent], *,
                 services: Any = None, concurrency: int = 4,
                 role_limits: dict[str, int] | None = None, lease_s: int = 600,
                 heartbeat_s: float | None = None, retry_base_s: float = 30,
                 after: AfterHook | None = None, outcome: Outcome | None = None,
                 owner: str | None = None, idle_wait_s: float = 60,
                 poll_s: float = 0.5) -> None:
        self.settings, self.db, self.agents = settings, db, agents
        self.services = services
        self.store = AgentStore(db, lease_s=lease_s)
        self.concurrency = max(1, concurrency)
        self.role_limits = {**DEFAULT_ROLE_LIMITS, **(role_limits or {})}
        self.heartbeat_s = heartbeat_s or min(30.0, max(1.0, lease_s / 4))
        self.retry_base_s = retry_base_s
        self.after, self.outcome = after, outcome
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}:{id(self) % 100_000}"
        self.idle_wait_s, self.poll_s = idle_wait_s, poll_s
        self.stats: dict[str, int] = {"succeeded": 0, "failed": 0, "retried": 0,
                                      "cancelled": 0, "timed_out": 0, "max_parallel": 0}

    # ------------------------------------------------------------------ loop
    async def run(self, *, until_idle: bool = True, max_seconds: float | None = None,
                  max_tasks: int | None = None) -> dict[str, int]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        running: dict[asyncio.Task[None], int] = {}
        claimed = 0
        try:
            while True:
                stop = self.settings.stop_file.exists()
                out_of_time = max_seconds is not None and loop.time() - started > max_seconds
                if not stop and not out_of_time:
                    await asyncio.to_thread(self._housekeeping)
                    while len(running) < self.concurrency and (
                            max_tasks is None or claimed < max_tasks):
                        task = await asyncio.to_thread(
                            self.store.claim, self.owner, self.role_limits, set(self.agents))
                        if task is None:
                            break
                        claimed += 1
                        running[asyncio.create_task(self._execute(task))] = task.id
                    self.stats["max_parallel"] = max(self.stats["max_parallel"], len(running))
                if not running:
                    if stop or out_of_time or (max_tasks is not None and claimed >= max_tasks):
                        break
                    await asyncio.to_thread(self._housekeeping)
                    more, due = await asyncio.to_thread(self.store.has_work)
                    if not more:
                        break
                    if until_idle and due is not None:
                        wait = (due - _now()).total_seconds()
                        if wait > self.idle_wait_s:
                            break  # only backed-off retries remain; a later run picks them up
                    await asyncio.sleep(self.poll_s)
                    continue
                done, _ = await asyncio.wait(running, timeout=self.poll_s,
                                             return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    running.pop(finished, None)
        finally:
            for pending in running:
                pending.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            await asyncio.to_thread(self._housekeeping)
        if self.settings.stop_file.exists():
            self.stats["stopped"] = 1
        return dict(self.stats)

    def _housekeeping(self) -> None:
        self.store.recover_expired()
        self.store.enforce_deadlines()
        self.store.promote()
        self.store.finalize_goals(self.outcome)

    # ------------------------------------------------------------------ one task
    async def _execute(self, task: ClaimedTask) -> None:
        agent = self.agents[task.role]
        ctx = AgentContext(task, self.store, self.settings, self.db, self.services)
        work = asyncio.create_task(agent.run(ctx))
        beat = asyncio.create_task(self._heartbeat(task, ctx, work))
        self._audit("agent.task_started", task, {"attempt": task.attempts})
        try:
            output = await asyncio.wait_for(asyncio.shield(work), timeout=task.timeout_s)
        except TimeoutError:
            ctx.cancel_event.set()  # thread work stops cleanly
            ctx.thread_cancel.set()
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            state = await asyncio.to_thread(
                self.store.fail, task.id, self.owner, f"timed out after {task.timeout_s}s",
                retryable=True, retry_base_s=self.retry_base_s)
            self.stats["timed_out"] += 1
            self.stats["retried" if state == "ready" else "failed"] += 1
            self._audit("agent.task_timed_out", task, {"state": state})
        except (TaskCancelled, asyncio.CancelledError) as exc:
            ctx.thread_cancel.set()
            if not ctx.cancelled() and isinstance(exc, asyncio.CancelledError):
                work.cancel()
                await asyncio.to_thread(self.store.mark_cancelled, task.id, self.owner,
                                        "runtime shut down")
                raise
            await asyncio.to_thread(self.store.mark_cancelled, task.id, self.owner,
                                    "cancelled on request")
            self.stats["cancelled"] += 1
            self._audit("agent.task_cancelled", task, {})
        except Exception as exc:  # noqa: BLE001 - every failure is recorded on the task
            retry = not isinstance(exc, NON_RETRYABLE)
            state = await asyncio.to_thread(
                self.store.fail, task.id, self.owner, f"{exc.__class__.__name__}: {exc}",
                retryable=retry, retry_base_s=self.retry_base_s)
            self.stats["retried" if state == "ready" else "failed"] += 1
            self._audit("agent.task_failed", task, {"state": state,
                                                    "error": str(exc)[:300]})
            log.error("agent task %s (%s.%s) failed: %s", task.id, task.role, task.step, exc,
                      exc_info=exc)
        else:
            # Replan while this task is still `running`, so no dependent task can be promoted
            # before the plan is updated; then record the result.
            if self.after is not None and await asyncio.to_thread(
                    self.store.owns, task.id, self.owner):
                await asyncio.to_thread(self.after, self.store, task, output)
            ok = await asyncio.to_thread(self.store.complete, task.id, self.owner, output)
            if ok:
                self.stats["succeeded"] += 1
                self._audit("agent.task_succeeded", task,
                            {"messages": len(ctx.sent), "ai_calls": ctx.ai_calls})
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    async def _heartbeat(self, task: ClaimedTask, ctx: AgentContext,
                         work: asyncio.Task[dict[str, Any]]) -> None:
        poll_s = min(max(self.heartbeat_s, 0.05), 1.0)
        last_db_beat = 0.0
        while not work.done():
            await asyncio.sleep(poll_s)
            if self.settings.stop_file.exists():
                ctx.cancel_event.set()
                ctx.thread_cancel.set()
                work.cancel()
                return
            last_db_beat += poll_s
            if last_db_beat < self.heartbeat_s:
                continue
            last_db_beat = 0.0
            try:
                mine = await asyncio.to_thread(self.store.heartbeat, task.id, self.owner)
                stop = await asyncio.to_thread(self.store.cancel_requested, task.goal_id)
            except Exception:  # noqa: BLE001 - a missed beat is retried next interval
                log.debug("agent heartbeat failed", exc_info=True)
                continue
            if stop or not mine or self.settings.stop_file.exists():
                ctx.cancel_event.set()
                ctx.thread_cancel.set()
                work.cancel()
                return

    def _audit(self, action: str, task: ClaimedTask, details: dict[str, Any]) -> None:
        try:
            with self.db.session() as s:
                audit.append(s, f"agent:{task.role}", action, task.goal_target,
                             {"goal_id": task.goal_id, "task_id": task.id, "step": task.step,
                              **details})
        except Exception:  # noqa: BLE001 - auditing must not break the task loop
            log.warning("could not audit %s", action, exc_info=True)


def _now() -> Any:
    from nexus.agents.store import now

    return now()


async def run_blocking(ctx: AgentContext, fn: Callable[..., Any], *args: Any,
                       **kwargs: Any) -> Any:
    """Run blocking work in a thread; it is passed `should_cancel` when it accepts one."""
    ctx.check_cancelled()
    result = await asyncio.to_thread(fn, *args, **kwargs)
    ctx.check_cancelled()
    return result

