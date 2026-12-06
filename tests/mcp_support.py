"""Shared support for tests that run the lockkeeper MCP server against a served mock Jira."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

import pytest
import uvicorn
from sluice.tools import ToolRegistry

from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, make_write_client
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.mockjira.http import asgi_app
from lockkeeper.tools.mcp_binding import mcp_registry

EMAIL = "svc@example.com"
TOKEN = "tok-9f3c1e7a-secret"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Served:
    def __init__(self, mock: MockJira, url: str) -> None:
        self.mock = mock
        self.url = url


@pytest.fixture
def serve() -> Iterator[Callable[[], Served]]:
    """Serve a fresh mock over HTTP on a free port; every server stops at teardown."""
    running: list[tuple[uvicorn.Server, threading.Thread]] = []

    def start() -> Served:
        from conftest import BASE_FIXTURE

        mock = MockJira(now_ms)
        mock.load(load_fixture(BASE_FIXTURE))
        server = uvicorn.Server(
            uvicorn.Config(asgi_app(mock), host="127.0.0.1", port=0, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        running.append((server, thread))
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        return Served(mock, f"http://127.0.0.1:{port}")

    try:
        yield start
    finally:
        for server, thread in running:
            server.should_exit = True
            thread.join(timeout=10)


def config_for(served: Served, tmp_path: Path) -> tuple[LockkeeperConfig, Path]:
    from conftest import EXAMPLE_CONFIG

    text = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
        'site_url = "https://mock.atlassian.net"', f'site_url = "{served.url}"'
    )
    path = tmp_path / "lockkeeper.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path), path


def gateway(cfg: LockkeeperConfig, url: str) -> JiraGateway:
    return JiraGateway(
        JiraClient(url, EMAIL, TOKEN), cfg, write_client=make_write_client(url, EMAIL, TOKEN)
    )


def credentials_file(served: Served, tmp_path: Path, mode: int = 0o600) -> Path:
    path = tmp_path / "jira.credentials"
    path.write_text(
        f"# placeholder credentials\n\nJIRA_BASE_URL={served.url}\n"
        f"JIRA_EMAIL={EMAIL}\nJIRA_API_TOKEN={TOKEN}\n",
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def server_command(
    served: Served, tmp_path: Path, config: Path, *extra: str, writes: bool = True
) -> tuple[str, list[str]]:
    creds = credentials_file(served, tmp_path)
    args = [
        "-m",
        "lockkeeper.mcp_server",
        "--config",
        str(config),
        "--credentials-file",
        str(creds),
        *(["--allow-writes"] if writes else []),
        *extra,
    ]
    return sys.executable, args


def mcp(
    served: Served, tmp_path: Path, *extra: str, writes: bool = True
) -> tuple[LockkeeperConfig, AbstractContextManager[ToolRegistry]]:
    cfg, path = config_for(served, tmp_path)
    command, args = server_command(served, tmp_path, path, *extra, writes=writes)
    return cfg, mcp_registry(cfg, gateway(cfg, served.url), command=command, args=args)
