"""Serve the mock Jira over HTTP for uvicorn, with the same core as the in-process transport."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from lockkeeper.mockjira.core import MockJira

TIMEOUT_SLEEP_S = 10.0
_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH"]


def asgi_app(
    mock: MockJira,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Starlette:
    """Build a Starlette app that hands every request to `mock.handle`.

    A `commit_then_timeout` fault commits the write, then sleeps 10 s before answering.
    """

    async def endpoint(request: Request) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            return Response(
                json.dumps(
                    {
                        "errorMessages": ["Request body is not valid JSON."],
                        "errors": {},
                        "status": 400,
                    }
                ),
                status_code=400,
                media_type="application/json",
            )
        resp = mock.handle(request.method, request.url.path, dict(request.query_params), body)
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
