from __future__ import annotations

import asyncio
import dataclasses
import json
import random
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import httpx
import pytest
from sluice.core.model import Message, ToolSpec
from sluice.models.base import ModelReply
from test_runner import Rig

from conftest import BASE_FIXTURE, Clock
from lockkeeper import cli
from lockkeeper.agent.load import LoadModel, load_request
from lockkeeper.api.app import create_app
from lockkeeper.cluster.audit import TERMINAL_LIFECYCLES
from lockkeeper.cluster.loadgen import (
    LoadSpec,
    parse_delay,
    parse_mix,
    quantile,
    run_load,
)
from lockkeeper.config import LockkeeperConfig, ProjectConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture, with_load_issues
from lockkeeper.runner import Runner

SECRET = b"s" * 32
RECORD_KEYS = {
    "tag",
    "task_id",
    "client",
    "user",
    "kind",
    "key",
    "decision",
    "t_submit",
    "t_proposal",
    "t_decided",
    "t_final",
    "lifecycle",
    "error",
    "decision_retries",
}


class SlowModel:
    """A load model that takes `delay_s` to answer."""

    provider = "load"

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s
        self._inner = LoadModel()

    def complete(
        self, model: str, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        time.sleep(self._delay_s)
        return self._inner.complete(model, system, messages, tools)


class WallClock(Clock):
    """The real clock, in the shape of the tests' `Clock`."""

    def __call__(self) -> int:
        return int(time.time() * 1000)


class Live:
    """A real uvicorn server over an in-memory service with running `Runner` threads."""

    def __init__(
        self,
        make_client: Callable[[MockJira], JiraClient],
        cfg: LockkeeperConfig,
        *,
        model: Any = None,
        max_stream_s: float = 600.0,
    ) -> None:
        import uvicorn

        wall = WallClock()
        mock = MockJira(wall)
        mock.load(with_load_issues(load_fixture(BASE_FIXTURE), 16))
        load = ProjectConfig("LOAD", ("lee",), {})
        cfg = dataclasses.replace(cfg, projects=(*cfg.projects, load))
        self.rig = Rig(mock, make_client, cfg, wall, [], model=model or LoadModel())
        self.runner = Runner(self.rig.lk, self.rig.store, self.rig.clock, threads=3)
        self.rig.runner = self.runner
        app = create_app(
            self.rig.lk,
            self.runner,
            session_secret=SECRET,
            cfg=cfg,
            poll_interval_s=0.02,
            max_stream_s=max_stream_s,
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.runner.start()
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive(), "server thread died"
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)
        self.runner.stop(1.0)


@pytest.fixture
def live_factory(
    make_client: Callable[[MockJira], JiraClient], cfg: LockkeeperConfig
) -> Iterator[Callable[..., Live]]:
    started: list[Live] = []

    def build(**kw: Any) -> Live:
        server = Live(make_client, cfg, **kw)
        started.append(server)
        server.start()
        return server

    try:
        yield build
    finally:
        for server in started:
            server.stop()


def spec_for(live: Live, **kw: Any) -> LoadSpec:
    base: dict[str, Any] = {
        "api": live.url,
        "run": "r",
        "users": ["dana", "lee"],
        "clients": 2,
        "tasks": 6,
        "first_index": 1,
        "mix": {"create": 0.6, "comment": 0.2, "update": 0.2},
        "reject_ratio": 0.5,
        "approve_delay_s": (0.0, 0.05),
        "seed": 3,
        "task_deadline_s": 20.0,
        "total_deadline_s": 40.0,
    }
    base.update(kw)
    return LoadSpec(**base)


def run(spec: LoadSpec) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    summary = asyncio.run(run_load(spec, records.append))
    return records, dict(summary)


def test_a_small_run_records_every_task_with_a_proposal_and_a_final_state(
    live_factory: Callable[..., Live],
) -> None:
    live = live_factory()
    spec = spec_for(live)
    records, summary = run(spec)

    assert len(records) == 6
    assert len({r["tag"] for r in records}) == 6
    assert all(set(r) == RECORD_KEYS for r in records)
    for r in records:
        assert r["error"] is None
        assert r["t_proposal"] >= r["t_submit"]
        assert r["t_final"] >= r["t_decided"] >= r["t_proposal"]
        assert r["lifecycle"] in TERMINAL_LIFECYCLES
    by_tag = {r["tag"]: r for r in records}
    expected_rejects = 0
    for i in range(1, 7):
        rng = random.Random(f"{spec.seed}:{i}")
        kind = rng.choices(list(spec.mix), weights=list(spec.mix.values()))[0]
        rejected = rng.random() < spec.reject_ratio
        record = by_tag[f"r-{i}"]
        assert record["kind"] == kind
        assert record["key"] == f"LOAD-{i}"
        assert record["decision"] == ("reject" if rejected else "approve")
        expected_rejects += rejected
    assert sum(r["decision"] == "reject" for r in records) == expected_rejects
    assert {r["user"] for r in records} <= {"dana", "lee"}
    assert summary["run"] == "r"
    assert summary["tasks"] == 6
    assert summary["by_lifecycle"] == {"notified": 6}
    assert summary["errors"] == 0
    assert summary["submit_errors"] == 0
    assert summary["ttp_s"]["n"] == 6
    assert summary["ttp_s"]["p50"] <= summary["ttp_s"]["p99"] <= summary["ttp_s"]["max"]
    assert summary["throughput_tasks_per_s"] > 0
    expected_text = load_request("r", 1, by_tag["r-1"]["kind"])
    task = live.rig.lk.view(by_tag["r-1"]["task_id"], "dana")
    assert task.request == expected_text


def test_a_stream_that_ends_early_falls_back_to_polling(
    live_factory: Callable[..., Live],
) -> None:
    live = live_factory(max_stream_s=0.01)
    records, summary = run(spec_for(live, tasks=3, reject_ratio=0.0))
    assert [r["error"] for r in records] == [None, None, None]
    assert {r["lifecycle"] for r in records} == {"notified"}
    assert summary["by_lifecycle"] == {"notified": 3}


def test_the_run_stops_at_the_total_deadline(live_factory: Callable[..., Live]) -> None:
    live = live_factory(model=SlowModel(5.0))
    spec = spec_for(live, tasks=2, total_deadline_s=1.0)
    started = time.monotonic()
    records, summary = run(spec)
    assert time.monotonic() - started < 4.0
    assert len(records) == 2
    assert [r["error"] for r in records] == ["deadline", "deadline"]
    assert all(r["task_id"] is not None for r in records)
    assert summary["errors"] == 2
    assert summary["by_lifecycle"].get("notified", 0) == 0


def test_a_submit_error_is_recorded_and_not_retried(live_factory: Callable[..., Live]) -> None:
    live = live_factory()
    spec = spec_for(live, tasks=4)
    live.stop()
    records, summary = run(spec)
    assert len(records) == 4
    assert summary["submit_errors"] == 4
    assert all(r["task_id"] is None and r["error"] for r in records)
    assert all(r["t_proposal"] is None and r["decision"] == "none" for r in records)
    assert summary["ttp_s"]["n"] == 0


def test_a_decision_the_api_refuses_is_recorded_and_not_retried(
    live_factory: Callable[..., Live], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = live_factory()
    real = httpx.AsyncClient.post
    seen: list[str] = []

    async def post(self: httpx.AsyncClient, url: Any, **kw: Any) -> httpx.Response:
        if str(url).endswith("/decision"):
            seen.append(str(url))
            kw["json"] = {**kw["json"], "plan_hash": "stale"}
        return await real(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    records, _summary = run(spec_for(live, tasks=1, clients=1, reject_ratio=0.0))
    assert len(seen) == 1
    (record,) = records
    assert record["decision"] == "approve"
    assert str(record["error"]).startswith("decision_http_4")
    assert record["decision_retries"] == 0
    assert record["t_decided"] is None


def test_a_decision_that_hits_a_server_error_is_retried(
    live_factory: Callable[..., Live], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = live_factory()
    real = httpx.AsyncClient.post
    failures = [2]

    async def post(self: httpx.AsyncClient, url: Any, **kw: Any) -> httpx.Response:
        if str(url).endswith("/decision") and failures[0] > 0:
            failures[0] -= 1
            return httpx.Response(503)
        return await real(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    records, _summary = run(spec_for(live, tasks=1, clients=1, reject_ratio=0.0))
    (record,) = records
    assert record["error"] is None
    assert record["decision_retries"] == 2
    assert record["lifecycle"] == "notified"


def test_quantiles_use_the_nearest_rank() -> None:
    values = [float(n) for n in range(1, 11)]
    assert quantile(values, 50) == 5.0
    assert quantile(values, 95) == 10.0
    assert quantile(values, 10) == 1.0
    assert quantile([], 50) is None


def test_the_option_parsers_refuse_nonsense() -> None:
    assert parse_mix("create=1,comment=1") == {"create": 0.5, "comment": 0.5}
    assert parse_delay("0:5") == (0.0, 5.0)
    for bad in ("create", "create=x", "other=1", "create=-1", "create=0"):
        with pytest.raises(ValueError, match="--mix"):
            parse_mix(bad)
    for bad in ("5", "5:1", "a:b", "-1:2"):
        with pytest.raises(ValueError, match="--approve-delay"):
            parse_delay(bad)


def test_the_cli_prints_records_then_the_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake(spec: LoadSpec, emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        assert spec.run == "z"
        assert spec.users[0] == "load01"
        assert spec.approve_delay_s == (0.0, 2.0)
        emit({"tag": "z-1"})
        return {"run": "z"}

    import lockkeeper.cluster.loadgen as module

    monkeypatch.setattr(module, "run_load", fake)
    argv = ["loadgen", "--api", "http://x", "--run", "z", "--clients", "1", "--tasks", "1"]
    code = cli.main([*argv, "--approve-delay", "0:2"])
    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("RECORD ")
    assert json.loads(lines[0][7:]) == {"tag": "z-1"}
    assert lines[-1].startswith("SUMMARY ")
    assert json.loads(lines[-1][8:]) == {"run": "z"}
