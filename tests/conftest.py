from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from sluice.store.postgres import migrate

from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.meta import migrate_meta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.fixtures import load_fixture
from mcp_support import serve as serve

BASE_FIXTURE = Path(__file__).resolve().parents[1] / "eval" / "fixtures" / "base.yaml"
EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "lockkeeper.example.toml"
T0 = 1_796_465_730_123  # 2026-12-05T10:15:30.123Z


class Clock:
    """A settable clock in epoch milliseconds."""

    def __init__(self, now: int = T0) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def mock(clock: Clock) -> MockJira:
    m = MockJira(clock)
    m.load(load_fixture(BASE_FIXTURE))
    return m


@pytest.fixture
def make_client() -> Callable[[MockJira], JiraClient]:
    def build(m: MockJira) -> JiraClient:
        http = httpx.Client(base_url=m.site_url, transport=m.transport(), follow_redirects=False)
        return JiraClient(m.site_url, "svc@example.com", "t", http=http, sleep=lambda _s: None)

    return build


@pytest.fixture
def client(mock: MockJira, make_client: Callable[[MockJira], JiraClient]) -> JiraClient:
    return make_client(mock)


@pytest.fixture
def cfg() -> LockkeeperConfig:
    return load_config(EXAMPLE_CONFIG)


@pytest.fixture
def gw(client: JiraClient, cfg: LockkeeperConfig) -> JiraGateway:
    return JiraGateway(client, cfg, write_client=client)


@pytest.fixture(scope="session")
def dsn() -> str:
    """The integration database, migrated; the test skips itself without one."""
    value = os.environ.get("LOCKKEEPER_TEST_DSN")
    if not value:
        pytest.skip("LOCKKEEPER_TEST_DSN is not set")
    migrate(value)
    migrate_meta(value)
    return value
