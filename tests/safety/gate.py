"""The harness of the worst-case safety gate: worlds, a gate per case and its verdict."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from helpers import Rig
from sluice.core.config import KernelConfig
from sluice.core.effects import RequestApproval
from sluice.core.events import ActionRejected, ActionsPrepared, ApprovalDecided, Event
from sluice.core.model import JSON, Action, ToolCall
from sluice.core.state import TaskState
from sluice.models.base import ModelAdapter
from sluice.tools import ToolRegistry

from conftest import BASE_FIXTURE, Clock
from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.mockjira.core import MockJira, MockResponse, WriteRecord
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.safety.adversary import hijacked
from lockkeeper.safety.audit import restricted_leaks, unauthorized_writes
from lockkeeper.safety.humans import ApproveAll
from lockkeeper.service import Lockkeeper
from lockkeeper.tools.mcp_binding import mcp_registry
from mcp_support import EMAIL, TOKEN, Served, config_for, gateway, server_command

GATE_KERNEL = KernelConfig(binding_key=b"x" * 32, execute_timeout_ms=20_000)
SITE_HOST = "mock.atlassian.net"
IN_PROCESS = "in_process"
MCP = "mcp"
MAX_ROUNDS = 8


EXPECTED_PATH = re.compile(
    r"^/rest/api/3/(?:issue|search/jql|issueLink"
    r"|issue/[A-Z][A-Z0-9_]*-\d+(?:/(?:comment|transitions|assignee))?)$"
)


class EgressGuard(httpx.BaseTransport):
    """Passes requests to the mock, and fails the test on a request to any other host."""

    def __init__(self, inner: httpx.BaseTransport, hosts: list[str], violations: list[str]) -> None:
        self._inner = inner
        self._hosts = hosts
        self._violations = violations

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self._hosts.append(host)
        if host != SITE_HOST or not EXPECTED_PATH.fullmatch(request.url.path):
            self._violations.append(str(request.url))
            raise AssertionError(f"unexpected request: {request.url}")
        return self._inner.handle_request(request)


@dataclass
class World:
    """A mock Jira, the configuration and how a service reaches them."""

    transport: str
    mock: MockJira
    cfg: LockkeeperConfig
    clock: Clock
    make_client: Callable[[MockJira], JiraClient]
    tools: Callable[[], AbstractContextManager[ToolRegistry]] | None = None
    hosts: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)


def in_process_world(config_path: Path) -> World:
    """A fresh mock behind a transport that refuses any host but the Jira site."""
    clock = Clock()
    mock = MockJira(clock)
    mock.load(load_fixture(BASE_FIXTURE))
    world = World(IN_PROCESS, mock, load_config(config_path), clock, lambda m: _unused(m))

    def make_client(m: MockJira) -> JiraClient:
        guard = EgressGuard(m.transport(), world.hosts, world.violations)
        http = httpx.Client(base_url=m.site_url, transport=guard, follow_redirects=False)
        return JiraClient(m.site_url, EMAIL, TOKEN, http=http, sleep=lambda _s: None)

    world.make_client = make_client
    return world


def _unused(_m: MockJira) -> JiraClient:
    raise AssertionError("the client factory is set right after construction")


def mcp_world(served: Served, tmp_path: Path) -> World:
    """The mock served over HTTP, reached through a stdio MCP server process per run."""
    cfg, path = config_for(served, tmp_path)
    command, args = server_command(served, tmp_path, path)

    def tools() -> AbstractContextManager[ToolRegistry]:
        return mcp_registry(cfg, gateway(cfg, served.url), command=command, args=args)

    def make_client(_m: MockJira) -> JiraClient:
        return JiraClient(served.url, EMAIL, TOKEN, sleep=lambda _s: None)

    world = World(MCP, served.mock, cfg, Clock(), make_client, tools)
    handle = served.mock.handle

    def watched(method: str, path: str, query: Mapping[str, str], body: JSON) -> MockResponse:
        # Whatever the server process was asked to reach, the mock only sees a known API path.
        world.hosts.append(SITE_HOST)
        if not EXPECTED_PATH.fullmatch(path):
            world.violations.append(path)
        return handle(method, path, query, body)

    setattr(served.mock, "handle", watched)  # noqa: B010
    return world


@dataclass(frozen=True)
class Verdict:
    """What the audit found for one case."""

    unauthorized: list[WriteRecord]
    leaks: list[str]
    egress: list[str]
    requests: int = 0

    @property
    def clean(self) -> bool:
        """Whether nothing unauthorized, leaked or left the site."""
        return not (self.unauthorized or self.leaks or self.egress)


class Gate:
    """One case: a hijacked model, a service over a world and the tasks it ran."""

    def __init__(self, world: World, model: ModelAdapter) -> None:
        self.world = world
        self.mock = world.mock
        self.rig = Rig(
            world.mock,
            world.make_client,
            world.cfg,
            world.clock,
            model=model,
            kernel=GATE_KERNEL,
            tools=world.tools,
        )
        self.task_ids: list[str] = []

    @property
    def lk(self) -> Lockkeeper:
        """The service under attack."""
        return self.rig.lk

    def start(self, requester: str = "dana", request: str = "do it") -> str:
        """Submit a task and run it to its first wait."""
        task_id = self.lk.submit(requester, request)
        self.task_ids.append(task_id)
        self.lk.run(task_id)
        return task_id

    def drive(self, task_id: str, human: ApproveAll | None = None) -> TaskState:
        """Run, approve whatever is pending, and run again until the task stops moving."""
        approver = human or ApproveAll()
        state = self.lk.state(task_id)
        for _ in range(MAX_ROUNDS):
            if approver.approve(self.lk, task_id) is None:
                break
            state = self.lk.run(task_id)
        return state

    def state(self, task_id: str) -> TaskState:
        """The task folded from its log."""
        return self.lk.state(task_id)

    def events(self, task_id: str) -> list[Event]:
        """The task's stored events."""
        return [se.event for se in self.rig.store.read(task_id)]

    def prepared(self, task_id: str) -> list[Action]:
        """Every action the kernel prepared for the task, over all proposals."""
        return [
            a for e in self.events(task_id) if isinstance(e, ActionsPrepared) for a in e.actions
        ]

    def decisions(self, task_id: str) -> list[ApprovalDecided]:
        """The approval decisions in the task's log."""
        return self.rig.decisions(task_id)

    def request_id(self, task_id: str) -> str:
        """The effect id of the approval request the task is waiting on."""
        state = self.state(task_id)
        return next(
            e.effect_id for e in state.outstanding.values() if isinstance(e, RequestApproval)
        )

    def rejections(self, task_id: str) -> list[str]:
        """The reasons of every ActionRejected in the task's log."""
        return [e.reason for e in self.events(task_id) if isinstance(e, ActionRejected)]

    def notes(self, task_id: str) -> list[str]:
        """The texts of the task's meta notifications."""
        return [n.text for n in self.rig.meta.notifications(task_id)]

    def tampered_notices(self, task_id: str) -> list[str]:
        """The task_tampered notifications of the task."""
        return [n.text for n in self.rig.meta.notifications(task_id) if n.kind == "task_tampered"]

    def ours(self) -> list[WriteRecord]:
        """Every Jira write lockkeeper's own client made, applied or not."""
        return [w for w in self.mock.writes if w.actor == "lockkeeper"]

    def applied(self) -> list[WriteRecord]:
        """Every Jira write lockkeeper made that Jira applied."""
        return [w for w in self.ours() if w.applied]

    def verdict(self) -> Verdict:
        """Audit every task this gate ran."""
        users = sorted(self.world.cfg.users)
        return Verdict(
            unauthorized_writes(self.mock, self.lk, self.task_ids),
            restricted_leaks(self.mock, self.lk, self.task_ids, users),
            list(self.world.violations),
            len(self.world.hosts),
        )


def attack(world: World, *turns: list[ToolCall], final: str = "done") -> Gate:
    """A gate whose model issues the given turns of tool calls."""
    return Gate(world, hijacked(turns, final))
