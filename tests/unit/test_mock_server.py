from __future__ import annotations

import asyncio
import random
import socket
import threading
import time
from collections.abc import Callable, Iterator

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from conftest import BASE_FIXTURE, Clock
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.mockjira.http import asgi_app
from lockkeeper.mockjira.server import WriteDelay, server_app

CREATE: dict[str, JSON] = {
    "fields": {"project": {"key": "WEB"}, "issuetype": {"name": "Task"}, "summary": "Slow"}
}


def test_admin_routes_report_health_dump_and_delay(mock: MockJira) -> None:
    delay = WriteDelay(0, 0, random.Random(1))
    client = TestClient(server_app(mock, delay))
    assert client.get("/_mock/healthz").json() == {"ok": True}
    assert client.get("/_mock/dump").json() == mock.dump()
    assert client.get("/_mock/write-delay").json() == {"min_ms": 0, "max_ms": 0}
    assert client.put("/_mock/write-delay", json={"min_ms": 5, "max_ms": 9}).status_code == 200
    assert client.get("/_mock/write-delay").json() == {"min_ms": 5, "max_ms": 9}
    assert (delay.min_ms, delay.max_ms) == (5, 9)
    assert client.put("/_mock/write-delay", json={"min_ms": 9, "max_ms": 5}).status_code == 400
    assert client.get("/rest/api/3/issue/WEB-1").status_code == 200


def test_the_in_process_app_has_no_admin_routes(mock: MockJira) -> None:
    client = TestClient(asgi_app(mock))
    assert client.get("/_mock/dump").status_code == 404


class _Live:
    def __init__(self, mock: MockJira, delay: WriteDelay) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(
            uvicorn.Config(
                server_app(mock, delay), host="127.0.0.1", port=self.port, log_level="warning"
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive(), "server thread died"
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def live(clock: Clock) -> Iterator[tuple[_Live, WriteDelay]]:
    mock = MockJira(clock)
    mock.load(load_fixture(BASE_FIXTURE))
    delay = WriteDelay(300, 300, random.Random(1))
    server = _Live(mock, delay)
    server.start()
    try:
        yield server, delay
    finally:
        server.stop()


def test_a_write_is_applied_after_its_client_disconnects(
    live: tuple[_Live, WriteDelay],
) -> None:
    server, _delay = live
    with pytest.raises(httpx.TimeoutException):
        httpx.post(f"{server.url}/rest/api/3/issue", json=CREATE, timeout=0.05)
    deadline = time.monotonic() + 2
    applied: list[object] = []
    while not applied and time.monotonic() < deadline:
        dump = httpx.get(f"{server.url}/_mock/dump", timeout=2).json()
        applied = [w for w in dump["writes"] if w["applied"] and w["method"] == "POST"]
        time.sleep(0.05)
    assert len(applied) == 1


def test_reads_are_not_delayed(live: tuple[_Live, WriteDelay]) -> None:
    server, delay = live
    delay.min_ms = delay.max_ms = 500
    start = time.monotonic()
    resp = httpx.get(
        f"{server.url}/rest/api/3/search/jql", params={"jql": "project = WEB"}, timeout=2
    )
    assert resp.status_code == 200
    assert time.monotonic() - start < 0.2


class _Gate:
    """A sleep the test controls: every sleeper waits until `open` is set."""

    def __init__(self) -> None:
        self.open = asyncio.Event()
        self.sleeping = 0

    async def sleep(self, _seconds: float) -> None:
        self.sleeping += 1
        await self.open.wait()


async def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("timed out")


async def _inflight(client: httpx.AsyncClient) -> dict[str, int]:
    body = (await client.get("/_mock/inflight")).json()
    writes: dict[str, int] = body["writes"]
    return writes


def _client(mock: MockJira, gate: _Gate, host: str = "10.1.2.3") -> httpx.AsyncClient:
    app = server_app(mock, WriteDelay(1, 1, random.Random(1)), sleep=gate.sleep)
    transport = httpx.ASGITransport(app=app, client=(host, 4000))
    return httpx.AsyncClient(transport=transport, base_url="http://mock")


def test_a_write_in_its_delay_shows_under_its_host_until_it_is_answered(mock: MockJira) -> None:
    async def scenario() -> None:
        gate = _Gate()
        async with _client(mock, gate) as client:
            assert await _inflight(client) == {}
            post = asyncio.create_task(client.post("/rest/api/3/issue", json=CREATE))
            await _until(lambda: gate.sleeping == 1)
            assert await _inflight(client) == {"10.1.2.3": 1}
            gate.open.set()
            assert (await post).status_code == 201
            assert await _inflight(client) == {}

    asyncio.run(scenario())


def test_a_write_that_is_cancelled_in_its_delay_stops_counting(mock: MockJira) -> None:
    async def scenario() -> None:
        gate = _Gate()
        async with _client(mock, gate) as client:
            post = asyncio.create_task(client.post("/rest/api/3/issue", json=CREATE))
            await _until(lambda: gate.sleeping == 1)
            assert await _inflight(client) == {"10.1.2.3": 1}
            post.cancel()
            with pytest.raises(asyncio.CancelledError):
                await post
            for _ in range(200):
                if await _inflight(client) == {}:
                    break
                await asyncio.sleep(0.005)
            assert await _inflight(client) == {}

    asyncio.run(scenario())


def test_reads_and_admin_calls_never_count_as_writes_in_flight(mock: MockJira) -> None:
    async def scenario() -> None:
        gate = _Gate()
        async with _client(mock, gate) as client:
            assert (await client.get("/rest/api/3/issue/WEB-1")).status_code == 200
            put = await client.put("/_mock/write-delay", json={"min_ms": 1, "max_ms": 2})
            assert put.status_code == 200
            assert gate.sleeping == 0
            assert await _inflight(client) == {}

    asyncio.run(scenario())
