"""An in-cluster load generator: scripted clients that submit, wait for a proposal and decide.

Each record is one task's story with wall-clock times; the summary carries the time-to-proposal
quantiles. The records are also the audit's expectations (see `lockkeeper.cluster.audit`).

Summary counts: `requested` is the `--tasks` value; `tasks` is the number of tasks that got a
record. They differ when the total deadline ends the run before every task was started.
Sign-in happens before `t_submit` is stamped, so time to proposal never includes it.

How the audit reads a record: a record with a `task_id` and no `error` is expected to have
reached a terminal lifecycle with its `decision` applied. A record with a `task_id` and a
`decision_http_*` or `decision_unreachable` error never had its decision accepted, so the task
sits at `awaiting_approval` and the audit counts it as lost; it must not be read as a task that
was decided. A record with `error` of `deadline` or `task_deadline` is unfinished in the same way.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sluice.core.model import JSON

from lockkeeper.agent.load import load_request
from lockkeeper.api.sse import STOP_AT
from lockkeeper.cluster.audit import TERMINAL_LIFECYCLES
from lockkeeper.config import ConfigError, load_config

KINDS = ("create", "comment", "update")
CSRF = {"X-Requested-With": "lockkeeper"}
POLL_S = 0.5
DECISION_RETRY_S = 30.0
REQUEST_TIMEOUT = httpx.Timeout(10.0)
STREAM_TIMEOUT = httpx.Timeout(10.0, read=30.0)
DEFAULT_USERS = tuple(f"load{n:02d}" for n in range(1, 65))
Record = dict[str, JSON]


@dataclass(frozen=True)
class LoadSpec:
    """What one load run does."""

    api: str
    run: str
    users: Sequence[str]
    clients: int
    tasks: int
    first_index: int
    mix: Mapping[str, float]
    reject_ratio: float
    approve_delay_s: tuple[float, float]
    seed: int
    task_deadline_s: float
    total_deadline_s: float


class _StopError(Exception):
    """A task ends here with a short error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _Run:
    spec: LoadSpec
    emit: Callable[[Record], None]
    started: float
    next_index: int
    records: list[Record] = field(default_factory=list)
    finished: set[str] = field(default_factory=set)


def _user(spec: LoadSpec, client: int) -> str:
    return spec.users[client % len(spec.users)]


def plan_task(spec: LoadSpec, index: int) -> tuple[str, str, float]:
    """Return task `index`'s kind, verdict and approve delay.

    Each task has its own generator seeded from `seed` and the index, so the plan does not
    depend on which client takes the task. Draw order: kind, then reject, then delay.
    """
    rng = random.Random(f"{spec.seed}:{index}")
    kind = rng.choices(list(spec.mix), weights=list(spec.mix.values()))[0]
    verdict = "reject" if rng.random() < spec.reject_ratio else "approve"
    return kind, verdict, rng.uniform(*spec.approve_delay_s)


def quantile(values: Sequence[float], percent: float) -> float | None:
    """Return the nearest-rank `percent` quantile of `values`, or None when there are none."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percent / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def parse_mix(text: str) -> dict[str, float]:
    """Parse `create=0.6,comment=0.2` into weights that sum to one."""
    weights: dict[str, float] = {}
    for part in text.split(","):
        name, sep, value = part.partition("=")
        try:
            weight = float(value)
        except ValueError:
            weight = -1.0
        if not sep or name not in KINDS or weight < 0 or name in weights:
            raise ValueError(f"--mix must look like create=0.6,comment=0.2; got {text!r}")
        weights[name] = weight
    total = sum(weights.values())
    if total <= 0:
        raise ValueError("--mix needs a positive weight")
    return {name: weight / total for name, weight in weights.items()}


def parse_delay(text: str) -> tuple[float, float]:
    """Parse `MIN:MAX` seconds."""
    low, sep, high = text.partition(":")
    try:
        pair = (float(low), float(high))
    except ValueError:
        pair = (-1.0, -1.0)
    if not sep or pair[0] < 0 or pair[0] > pair[1]:
        raise ValueError(
            f"--approve-delay must look like MIN:MAX with 0 <= MIN <= MAX, got {text!r}"
        )
    return pair


def _blank(spec: LoadSpec, index: int, client: int, kind: str) -> Record:
    return {
        "tag": f"{spec.run}-{index}",
        "task_id": None,
        "client": client,
        "user": _user(spec, client),
        "kind": kind,
        "key": f"LOAD-{index}",
        "decision": "none",
        "t_submit": None,
        "t_proposal": None,
        "t_decided": None,
        "t_final": None,
        "lifecycle": None,
        "error": None,
        "decision_retries": 0,
    }


class _Client:
    """One signed-in user: its own HTTP session and the steps of one task."""

    def __init__(self, http: httpx.AsyncClient, user: str) -> None:
        self._http = http
        self._user = user
        self._signed_in = False

    async def sign_in(self) -> None:
        if self._signed_in:
            return
        try:
            response = await self._http.post(
                "/api/session", json={"username": self._user}, timeout=REQUEST_TIMEOUT
            )
        except httpx.HTTPError as exc:
            raise _StopError("signin_unreachable") from exc
        if response.status_code != 200:
            raise _StopError(f"signin_http_{response.status_code}")
        self._signed_in = True

    async def submit(self, request: str) -> str:
        """POST the task once, never retried; the session must exist already."""
        try:
            response = await self._http.post(
                "/api/tasks", json={"request": request}, timeout=REQUEST_TIMEOUT
            )
        except httpx.HTTPError as exc:
            raise _StopError("submit_unreachable") from exc
        if response.status_code != 200:
            raise _StopError(f"submit_http_{response.status_code}")
        return str(response.json()["task_id"])

    async def view(self, task_id: str, deadline: float) -> Mapping[str, JSON]:
        """GET the task, retrying connection errors and 5xx until `deadline`."""
        while True:
            try:
                response = await self._http.get(f"/api/tasks/{task_id}", timeout=REQUEST_TIMEOUT)
            except httpx.HTTPError:
                response = None
            if response is not None and response.status_code == 200:
                body: Mapping[str, JSON] = response.json()
                return body
            if response is not None and response.status_code < 500:
                raise _StopError(f"view_http_{response.status_code}")
            await _pause(POLL_S, deadline)

    async def _stream_until_stop(self, task_id: str) -> str | None:
        """Read `state` events until one names a lifecycle in STOP_AT; None if the stream ends."""
        url = f"/api/tasks/{task_id}/stream"
        try:
            async with self._http.stream("GET", url, timeout=STREAM_TIMEOUT) as response:
                if response.status_code != 200:
                    return None
                event = ""
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:") and event == "state":
                        lifecycle = json.loads(line[5:]).get("lifecycle")
                        if lifecycle in STOP_AT:
                            return str(lifecycle)
        except (httpx.HTTPError, ValueError):
            return None
        return None

    async def await_stop(self, task_id: str, deadline: float) -> str:
        """Wait for the proposal or a stop state: by stream first, then by polling."""
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                found = await self._stream_until_stop(task_id)
        except TimeoutError as exc:
            raise _StopError("task_deadline") from exc
        if found is not None:
            return found
        while True:
            lifecycle = str((await self.view(task_id, deadline)).get("lifecycle"))
            if lifecycle in STOP_AT or lifecycle in TERMINAL_LIFECYCLES:
                return lifecycle
            await _pause(POLL_S, deadline)

    async def decide(self, task_id: str, verdict: str, record: Record, deadline: float) -> None:
        """POST the decision: retry connection errors and 5xx for 30 s, never a 4xx."""
        view = await self.view(task_id, deadline)
        body = {"plan_hash": view.get("plan_hash"), "decision": verdict}
        give_up = min(deadline, time.monotonic() + DECISION_RETRY_S)
        retries = 0
        while True:
            try:
                response = await self._http.post(
                    f"/api/tasks/{task_id}/decision", json=body, timeout=REQUEST_TIMEOUT
                )
                status = response.status_code
            except httpx.HTTPError:
                status = 0
            if status == 200:
                return
            if 400 <= status < 500:
                if retries and await self._already_decided(task_id, deadline):
                    return
                raise _StopError(f"decision_http_{status}")
            if time.monotonic() >= give_up:
                if give_up >= deadline:
                    raise _StopError("task_deadline")
                raise _StopError(f"decision_http_{status}" if status else "decision_unreachable")
            await _pause(POLL_S, deadline)
            retries += 1
            record["decision_retries"] = retries

    async def _already_decided(self, task_id: str, deadline: float) -> bool:
        """After a 4xx on a retry: did an earlier attempt apply and only its reply get lost?"""
        view = await self.view(task_id, deadline)
        return view.get("lifecycle") != "awaiting_approval"


async def _pause(seconds: float, deadline: float) -> None:
    if time.monotonic() + seconds >= deadline:
        raise _StopError("task_deadline")
    await asyncio.sleep(seconds)


async def _drive(
    client: _Client,
    record: Record,
    spec: LoadSpec,
    index: int,
    plan: tuple[str, str, float],
    deadline: float,
) -> None:
    _kind, verdict, delay = plan
    await client.sign_in()
    record["t_submit"] = time.time()
    record["task_id"] = task_id = await client.submit(
        load_request(spec.run, index, str(record["kind"]))
    )
    lifecycle = await client.await_stop(task_id, deadline)
    record["lifecycle"] = lifecycle
    if lifecycle != "awaiting_approval":
        record["t_final"] = time.time()
        return
    record["t_proposal"] = time.time()
    record["decision"] = verdict
    await _pause(delay, deadline)
    await client.decide(task_id, verdict, record, deadline)
    record["t_decided"] = time.time()
    while True:
        lifecycle = str((await client.view(task_id, deadline)).get("lifecycle"))
        record["lifecycle"] = lifecycle
        if lifecycle in TERMINAL_LIFECYCLES:
            record["t_final"] = time.time()
            return
        await _pause(POLL_S, deadline)


async def _worker(state: _Run, number: int, http: httpx.AsyncClient) -> None:
    spec = state.spec
    client = _Client(http, _user(spec, number))
    last = spec.first_index + spec.tasks
    while state.next_index < last:
        index = state.next_index
        state.next_index += 1
        plan = plan_task(spec, index)
        record = _blank(spec, index, number, plan[0])
        state.records.append(record)
        total_end = state.started + spec.total_deadline_s
        deadline = min(time.monotonic() + spec.task_deadline_s, total_end)
        try:
            await _drive(client, record, spec, index, plan, deadline)
        except _StopError as stop:
            late = stop.code == "task_deadline" and deadline >= total_end
            record["error"] = "deadline" if late else stop.code
        except Exception as exc:
            record["error"] = f"client_error:{type(exc).__name__}"
        state.finished.add(str(record["tag"]))
        state.emit(record)


def _summary(spec: LoadSpec, records: Sequence[Record], wall_s: float) -> dict[str, JSON]:
    times = [
        float(r["t_proposal"]) - float(r["t_submit"])  # type: ignore[arg-type]
        for r in records
        if r["t_proposal"] is not None and r["t_submit"] is not None
    ]
    by_lifecycle = Counter(str(r["lifecycle"]) for r in records if r["lifecycle"] is not None)
    terminal = sum(1 for r in records if r["lifecycle"] in TERMINAL_LIFECYCLES)
    return {
        "run": spec.run,
        "requested": spec.tasks,
        "tasks": len(records),
        "by_lifecycle": dict(by_lifecycle),
        "submit_errors": sum(1 for r in records if str(r["error"]).startswith("submit_")),
        "errors": sum(1 for r in records if r["error"] is not None),
        "ttp_s": {
            "p50": quantile(times, 50),
            "p95": quantile(times, 95),
            "p99": quantile(times, 99),
            "max": max(times) if times else None,
            "n": len(times),
        },
        "throughput_tasks_per_s": terminal / wall_s if wall_s > 0 else 0.0,
        "wall_s": wall_s,
    }


async def run_load(spec: LoadSpec, emit: Callable[[Record], None]) -> dict[str, JSON]:
    """Run the load: `clients` workers share a counter of task indexes. Returns the summary.

    Work still going at `total_deadline_s` is cancelled and its records carry `error="deadline"`.
    """
    if spec.clients < 1 or not spec.users:
        raise ValueError("a load run needs at least one client and one user")
    started = time.monotonic()
    state = _Run(spec, emit, started, spec.first_index)
    https = [
        httpx.AsyncClient(base_url=spec.api, headers=CSRF, timeout=REQUEST_TIMEOUT)
        for _ in range(spec.clients)
    ]
    workers = [asyncio.ensure_future(_worker(state, n, http)) for n, http in enumerate(https)]
    try:
        await asyncio.wait(workers, timeout=spec.total_deadline_s)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for http in https:
            await http.aclose()
    for record in state.records:
        if record["tag"] not in state.finished:
            record["error"] = "deadline"
            emit(record)
    return _summary(spec, state.records, time.monotonic() - started)


def run_command(spec: LoadSpec) -> int:
    """Run the `loadgen` command: RECORD lines, then one SUMMARY line."""

    def emit(record: Record) -> None:
        sys.stdout.write(f"RECORD {json.dumps(record, sort_keys=True)}\n")
        sys.stdout.flush()

    summary = asyncio.run(run_load(spec, emit))
    sys.stdout.write(f"SUMMARY {json.dumps(summary, sort_keys=True)}\n")
    sys.stdout.flush()
    return 0


def users_from(config: Path | None) -> list[str]:
    """Return the config's `load*` users, or the default `load01`..`load64`."""
    if config is None:
        return list(DEFAULT_USERS)
    users = sorted(name for name in load_config(config).users if name.startswith("load"))
    if not users:
        raise ConfigError(f"{config} has no load* users")
    return users
