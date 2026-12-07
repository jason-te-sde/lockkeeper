"""`build_service` and `serve` wired to a mock Jira, the MCP server and the demo model."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest
from sluice.core.model import Decision

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper import wiring
from lockkeeper.agent.models import DemoModel

pytestmark = pytest.mark.mcp

KEY = "ab" * 16


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(check: Callable[[], bool], what: str, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def test_the_demo_runs_end_to_end_over_mcp_against_the_mock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    port = free_port()
    built = wiring.build_service(
        EXAMPLE_CONFIG,
        dsn=None,
        mock_fixture=BASE_FIXTURE,
        mock_port=port,
        model=DemoModel(),
    )
    try:
        assert built.cfg.site_url == f"http://127.0.0.1:{port}"
        assert [p.name for p in tmp_path.iterdir()] != []
        built.runner.start()
        service = built.service
        task_id = service.submit("dana", "Raise WEB-3")
        wait_for(lambda: service.view(task_id, "dana").lifecycle == "awaiting_approval", "the card")
        view = service.view(task_id, "dana")
        service.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
        wait_for(lambda: service.view(task_id, "dana").lifecycle == "notified", "the write")
        assert service.view(task_id, "dana").answer == "Raised WEB-3 to Highest."
    finally:
        built.close()
    assert list(tmp_path.iterdir()) == []


def test_serve_starts_with_a_placeholder_app_and_stops_cleanly(tmp_path: Path) -> None:
    api, mock = free_port(), free_port()
    env = {
        **os.environ,
        "LOCKKEEPER_BINDING_KEY": KEY,
        "LOCKKEEPER_SESSION_SECRET": KEY,
        "TMPDIR": str(tmp_path),
    }
    env.pop("LOCKKEEPER_DSN", None)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lockkeeper.cli",
            "serve",
            "--config",
            str(EXAMPLE_CONFIG),
            "--mock-fixture",
            str(BASE_FIXTURE),
            "--mock-port",
            str(mock),
            "--scripted-demo",
            "--port",
            str(api),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:

        def answers() -> bool:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{api}/anything", timeout=1)
            except urllib.error.HTTPError as exc:
                return exc.code == 404
            except OSError:
                return False
            return False

        wait_for(answers, "the API to answer 404", timeout_s=20)
        proc.send_signal(signal.SIGTERM)
        _out, err = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0
    assert "memory only" in err
    assert list(tmp_path.iterdir()) == []


def test_serve_wiring_works_when_the_config_has_no_kb_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCKKEEPER_BINDING_KEY", KEY)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    lonely = tmp_path / "config"
    lonely.mkdir()
    config = lonely / "team.toml"
    config.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    assert not (lonely / "kb").exists()
    built = wiring.build_service(
        config, dsn=None, mock_fixture=BASE_FIXTURE, mock_port=free_port(), model=DemoModel()
    )
    try:
        built.runner.start()
        task_id = built.service.submit("dana", "Raise WEB-3")
        wait_for(
            lambda: built.service.view(task_id, "dana").lifecycle == "awaiting_approval", "the card"
        )
    finally:
        built.close()
