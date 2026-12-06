"""A server killed while a write is dispatched recovers with exactly one write."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import uvicorn

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.mockjira.http import asgi_app

pytestmark = pytest.mark.integration

KEY = "cd" * 16
SUMMARY = "Restart test task"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


@pytest.fixture
def served() -> Iterator[tuple[MockJira, str]]:
    mock = MockJira(now_ms)
    mock.load(load_fixture(BASE_FIXTURE))
    server = uvicorn.Server(
        uvicorn.Config(asgi_app(mock), host="127.0.0.1", port=0, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield mock, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def lingering(marker: str) -> list[str]:
    """Command lines of MCP server processes started for this test."""
    out = subprocess.run(
        ["pgrep", "-fl", "lockkeeper.mcp_server"], capture_output=True, text=True, check=False
    ).stdout
    return [line for line in out.splitlines() if marker in line]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers signal 0; ask ps for its state.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_a_server_killed_mid_write_recovers_with_exactly_one_write(
    dsn: str, served: tuple[MockJira, str], tmp_path: Path
) -> None:
    mock, url = served
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
        'site_url = "https://mock.atlassian.net"', f'site_url = "{url}"'
    )
    config = tmp_path / "lockkeeper.toml"
    config.write_text(text, encoding="utf-8")
    (tmp_path / "kb").symlink_to(EXAMPLE_CONFIG.parent / "kb")
    creds = tmp_path / "jira.env"
    creds.write_text(
        f"JIRA_BASE_URL={url}\nJIRA_EMAIL=svc@example.com\nJIRA_API_TOKEN=tok-restart\n",
        encoding="utf-8",
    )
    creds.chmod(0o600)
    env = {
        **os.environ,
        "LOCKKEEPER_DSN": dsn,
        "LOCKKEEPER_BINDING_KEY": KEY,
        "LOCKKEEPER_JIRA_ENV_FILE": str(creds),
    }
    for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        env.pop(name, None)
    command = [sys.executable, "-m", "lockkeeper.testing.restart_child"]
    marker = str(tmp_path)
    before = len(mock.issues)
    task_id = ""
    try:
        first = subprocess.Popen(
            [*command, "first", "--config", str(config)],
            env={**env, "LOCKKEEPER_TEST_HOOKS": "1", "LOCKKEEPER_TEST_KILL_AT": "after_dispatch"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = first.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            os.killpg(first.pid, signal.SIGKILL)
            first.communicate()
            raise
        assert first.returncode == -signal.SIGKILL, err
        # The child listed its own children just before it died: the MCP server must have been
        # running, or the check below would pass vacuously.
        servers = [
            line.removeprefix("child=").split(None, 1)
            for line in out.splitlines()
            if line.startswith("child=")
        ]
        servers = [parts for parts in servers if "lockkeeper.mcp_server" in parts[1]]
        assert servers, f"no MCP server was running at the kill; child output: {out!r}"
        assert all(marker in parts[1] for parts in servers)
        # It lives in its own session, so the kill did not reach it. It must notice that its
        # parent is gone (stdin closed) and exit by itself; pkill below is cleanup only.
        pids = [int(parts[0]) for parts in servers]
        deadline = time.monotonic() + 10
        while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not any(alive(pid) for pid in pids), "an orphaned MCP server did not exit by itself"
        assert lingering(marker) == []
        task_id = out.split("task_id=", 1)[1].split()[0]
        assert [w for w in mock.writes if w.actor == "lockkeeper"] == []
        with psycopg.connect(dsn) as conn:
            kinds = [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM sluice_events WHERE task_id=%s ORDER BY seq", (task_id,)
                )
            ]
        assert "ActionDispatched" in kinds
        assert "ActionCommitted" not in kinds

        second = subprocess.run(
            [*command, "second", "--config", str(config), "--task-id", task_id],
            env=env,
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
        )
        assert second.returncode == 0, second.stderr
        assert "recovered=1" in second.stdout
        assert "lifecycle=notified" in second.stdout
    finally:
        subprocess.run(["pkill", "-KILL", "-f", f"lockkeeper.mcp_server.*{marker}"], check=False)

    applied = [w for w in mock.writes if w.actor == "lockkeeper" and w.applied]
    assert len(applied) == 1
    created = [i for i in mock.issues.values() if i.summary == SUMMARY]
    assert len(created) == 1
    assert len(mock.issues) == before + 1
    time.sleep(0.2)
    assert lingering(marker) == []
