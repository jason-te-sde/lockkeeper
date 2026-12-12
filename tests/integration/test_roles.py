"""The API and worker roles over one Postgres: concurrent migrations, a kill and a drain."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import psycopg
import pytest

from conftest import BASE_FIXTURE
from lockkeeper.agent.load import load_request
from lockkeeper.wiring import migrate_all

pytestmark = pytest.mark.integration

KEY = "ef" * 16
CONFIG = Path(__file__).resolve().parents[2] / "deploy" / "k8s" / "base" / "lockkeeper.toml"
CSRF = {"X-Requested-With": "lockkeeper", "Content-Type": "application/json"}
WAIT_S = 60


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(check: Callable[[], bool], what: str, timeout_s: float = WAIT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.1)


def http(
    method: str, url: str, body: Any = None, cookie: str | None = None
) -> tuple[int, Any, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=dict(CSRF))
    if cookie:
        request.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw, status, headers = response.read(), response.status, response.headers
    except urllib.error.HTTPError as exc:
        raw, status, headers = exc.read(), exc.code, exc.headers
    return status, (json.loads(raw) if raw else None), headers


def reachable(url: str) -> Callable[[], bool]:
    def check() -> bool:
        try:
            return http("GET", url)[0] in (200, 503)
        except OSError:
            return False

    return check


@contextmanager
def fresh_schema(dsn: str, name: str) -> Iterator[str]:
    """Yield a DSN whose tables live in a new schema, dropped afterwards."""
    schema = f"{name}_{os.getpid()}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.execute(f"CREATE SCHEMA {schema}")
    try:
        yield f"{dsn}{'&' if '?' in dsn else '?'}options=-csearch_path%3D{schema}"
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_concurrent_migrations_all_succeed(dsn: str) -> None:
    with fresh_schema(dsn, "mig") as fresh:
        run_concurrent_migrations(fresh)


def run_concurrent_migrations(fresh: str) -> None:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            migrate_all(fresh)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
    assert not any(t.is_alive() for t in threads)
    assert errors == []


class Cluster:
    """The processes of one test, killed together at the end."""

    def __init__(self, dsn: str, tmp_path: Path) -> None:
        self.dsn = dsn
        self.tmp_path = tmp_path
        self.procs: list[subprocess.Popen[str]] = []
        self.mock_port = free_port()
        self.mock = f"http://127.0.0.1:{self.mock_port}"
        creds = tmp_path / "jira.env"
        creds.write_text(
            f"JIRA_BASE_URL={self.mock}\nJIRA_EMAIL=svc@example.com\nJIRA_API_TOKEN=tok-roles\n",
            encoding="utf-8",
        )
        creds.chmod(0o600)
        self.env = {
            **os.environ,
            "LOCKKEEPER_DSN": dsn,
            "LOCKKEEPER_BINDING_KEY": KEY,
            "LOCKKEEPER_SESSION_SECRET": KEY,
            "LOCKKEEPER_JIRA_ENV_FILE": str(creds),
        }
        for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "LOCKKEEPER_TEST_HOOKS"):
            self.env.pop(name, None)

    def spawn(self, args: list[str], extra: dict[str, str] | None = None) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-m", "lockkeeper.cli", *args],
            env={**self.env, **(extra or {})},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.procs.append(proc)
        return proc

    def start_mock(self) -> None:
        self.spawn(
            [
                "mock-jira",
                "--fixture",
                str(BASE_FIXTURE),
                "--load-issues",
                "5",
                "--write-delay-ms",
                "200:200",
                "--port",
                str(self.mock_port),
            ]
        )
        wait_for(reachable(f"{self.mock}/_mock/healthz"), "the mock Jira")

    def serve(
        self, role: str, port: int, extra: dict[str, str] | None = None
    ) -> subprocess.Popen[str]:
        flag = "--health-port" if role == "worker" else "--port"
        return self.spawn(
            [
                "serve",
                "--role",
                role,
                "--config",
                str(CONFIG),
                "--scripted-load",
                flag,
                str(port),
                *(["--claim-hold-s", "10"] if role == "worker" else []),
            ],
            extra,
        )

    def kill_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        for proc in self.procs:
            with suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=10)


@contextmanager
def cluster(dsn: str, tmp_path: Path, name: str) -> Iterator[Cluster]:
    """A cluster on its own schema, so tasks left by other tests do not run here."""
    with fresh_schema(dsn, name) as own:
        c = Cluster(own, tmp_path)
        try:
            yield c
        finally:
            c.kill_all()


def test_an_api_and_two_workers_finish_a_task_after_a_worker_is_killed_mid_write(
    dsn: str, tmp_path: Path
) -> None:
    with cluster(dsn, tmp_path, "kill") as c:
        c.start_mock()
        api_port, a_port, b_port = free_port(), free_port(), free_port()
        api = f"http://127.0.0.1:{api_port}"
        c.serve("api", api_port)
        wait_for(reachable(f"{api}/healthz"), "the API")
        status, _body, headers = http("POST", f"{api}/api/session", {"username": "load01"})
        assert status == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        status, task, _ = http(
            "POST", f"{api}/api/tasks", {"request": load_request("t1", 1, "create")}, cookie
        )
        assert status == 200
        task_id = task["task_id"]
        a = c.serve(
            "worker",
            a_port,
            {
                "LOCKKEEPER_TEST_HOOKS": "1",
                "LOCKKEEPER_TEST_KILL_P": "1",
                "LOCKKEEPER_TEST_KILL_POINTS": "after_execute",
            },
        )

        def lifecycle() -> str:
            return str(http("GET", f"{api}/api/tasks/{task_id}", None, cookie)[1]["lifecycle"])

        wait_for(lambda: lifecycle() == "awaiting_approval", "the approval card")
        view = http("GET", f"{api}/api/tasks/{task_id}", None, cookie)[1]
        status, _decided, _ = http(
            "POST",
            f"{api}/api/tasks/{task_id}/decision",
            {"plan_hash": view["plan_hash"], "decision": "approve"},
            cookie,
        )
        assert status == 200
        wait_for(lambda: a.poll() is not None, "worker A to die")
        assert a.returncode == -signal.SIGKILL, a.stderr.read() if a.stderr else ""
        c.serve("worker", b_port)
        wait_for(lambda: lifecycle() == "notified", "the task to finish on worker B")
        dump = http("GET", f"{c.mock}/_mock/dump")[1]
        created = [
            w
            for w in dump["writes"]
            if w["applied"] and w["method"] == "POST" and w["path"].endswith("/issue")
        ]
        assert len(created) == 1
        assert created[0]["body"]["fields"]["summary"] == "load t1-1"


def test_sigterm_drains_a_worker_and_exits_zero(dsn: str, tmp_path: Path) -> None:
    with cluster(dsn, tmp_path, "term") as c:
        c.start_mock()
        port = free_port()
        worker = c.serve("worker", port, {"LOCKKEEPER_DRAIN_S": "5"})
        wait_for(reachable(f"http://127.0.0.1:{port}/healthz"), "the worker's health endpoint")
        status, body, _ = http("GET", f"http://127.0.0.1:{port}/healthz")
        assert (status, body) == (200, {"ok": True, "running": 0})
        worker.send_signal(signal.SIGTERM)
        wait_for(lambda: worker.poll() is not None, "the worker to exit")
        assert worker.returncode == 0
