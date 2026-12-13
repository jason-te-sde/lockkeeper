"""Serve the mock Jira over HTTP for uvicorn, with the same core as the in-process transport."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from lockkeeper.mockjira.core import WRITE_METHODS, MockJira

TIMEOUT_SLEEP_S = 10.0
_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH"]


def asgi_app(
    mock: MockJira,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    write_delay_s: Callable[[], float] | None = None,
    track_write: Callable[[str], AbstractContextManager[None]] | None = None,
) -> Starlette:
    """Build a Starlette app that hands every request to `mock.handle`.

    A `commit_then_timeout` fault commits the write, then sleeps 10 s before answering.
    `write_delay_s`, when given, is sampled for each write (POST, PUT, DELETE, PATCH) outside
    `/_mock/` and slept before the mock handles it, so a client that gives up early still
    leaves its write applied. `track_write`, when given, is called with the client host
    ("unknown" when the request has none) and its context manager wraps the delay, so a caller
    can count the writes that are waiting.
    """

    async def endpoint(request: Request) -> Response:
        body = await request.body()
        path = request.url.path
        if (
            write_delay_s is not None
            and request.method in WRITE_METHODS
            and not path.startswith("/_mock/")
        ):
            host = request.client.host if request.client else "unknown"
            if track_write is None:
                await sleep(write_delay_s())
            else:
                with track_write(host):
                    await sleep(write_delay_s())
        resp = mock.handle_raw(request.method, path, dict(request.query_params), body)
        if resp.timeout:
            await sleep(TIMEOUT_SLEEP_S)
        if resp.body is None:
            return Response(status_code=resp.status, headers=resp.headers)
        return Response(
            json.dumps(resp.body),
            status_code=resp.status,
            headers=resp.headers,
            media_type="application/json",
        )

    return Starlette(routes=[Route("/{path:path}", endpoint, methods=_METHODS)])
