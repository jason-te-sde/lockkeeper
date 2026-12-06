"""The step stream: Server-Sent Events built from the task's event log."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable

from starlette.concurrency import run_in_threadpool

from lockkeeper.service import Lockkeeper, NotFound

STOP_AT = frozenset(
    {
        "awaiting_approval",
        "notified",
        "feedback_collected",
        "needs_attention",
        "cancelled",
        "answered",
    }
)
PING = ": ping\n\n"


def _event(name: str, data: object) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def stream_task(
    service: Lockkeeper,
    task_id: str,
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    poll_interval_s: float = 0.25,
    ping_interval_s: float = 15.0,
    max_duration_s: float = 600.0,
    monotonic: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """Yield `step` events, `state` events and ping comments until the task needs someone.

    The task is looked at again every `poll_interval_s`; the (heavier) view is built only when
    the event log has grown. The stream ends at `awaiting_approval`, at a terminal lifecycle, or
    when the client hangs up.
    """
    sent_steps = 0
    shown: str | None = None
    version = -1
    started = last_ping = monotonic()
    while not await is_disconnected():
        if monotonic() - started >= max_duration_s:
            yield _event("state", {"lifecycle": shown})
            return
        try:
            current = (await run_in_threadpool(service.state, task_id)).version
            if current != version:
                version = current
                view = await run_in_threadpool(service.view, task_id, "")
                for step in view.steps[sent_steps:]:
                    yield _event("step", {"at": step.at, "kind": step.kind, "text": step.text})
                sent_steps = len(view.steps)
                if view.lifecycle != shown:
                    shown = view.lifecycle
                    yield _event("state", {"lifecycle": shown})
                if shown in STOP_AT:
                    return
        except NotFound:
            return
        if monotonic() - last_ping >= ping_interval_s:
            last_ping = monotonic()
            yield PING
        await asyncio.sleep(poll_interval_s)
