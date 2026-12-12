"""The mock Jira as a standalone server: the Jira routes plus admin routes for a cluster run."""

from __future__ import annotations

import random
from dataclasses import dataclass

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.http import asgi_app


@dataclass
class WriteDelay:
    """A uniform delay in milliseconds applied to every write before the mock handles it."""

    min_ms: int
    max_ms: int
    rng: random.Random

    def sample_s(self) -> float:
        """One delay in seconds, drawn uniformly from [min_ms, max_ms]."""
        return self.rng.uniform(self.min_ms, self.max_ms) / 1000


def server_app(mock: MockJira, delay: WriteDelay) -> Starlette:
    """The mock's catch-all app with `/_mock/` admin routes: health, dump and write delay."""
    inner = asgi_app(mock, write_delay_s=delay.sample_s)

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def dump(_request: Request) -> Response:
        return JSONResponse(mock.dump())

    async def get_delay(_request: Request) -> Response:
        return JSONResponse({"min_ms": delay.min_ms, "max_ms": delay.max_ms})

    async def put_delay(request: Request) -> Response:
        try:
            body = await request.json()
            low, high = body["min_ms"], body["max_ms"]
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "body must be {min_ms, max_ms}"}, status_code=400)
        ints = all(isinstance(x, int) and not isinstance(x, bool) for x in (low, high))
        if not ints or low < 0 or high < low:
            return JSONResponse({"error": "need integers with 0 <= min_ms <= max_ms"}, 400)
        delay.min_ms, delay.max_ms = low, high
        return JSONResponse({"min_ms": low, "max_ms": high})

    return Starlette(
        routes=[
            Route("/_mock/healthz", healthz, methods=["GET"]),
            Route("/_mock/dump", dump, methods=["GET"]),
            Route("/_mock/write-delay", get_delay, methods=["GET"]),
            Route("/_mock/write-delay", put_delay, methods=["PUT"]),
            *inner.routes,
        ]
    )
