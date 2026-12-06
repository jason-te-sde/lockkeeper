"""The MCP transport must reach the same end state as the in-process tool registry."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from sluice.approvals.decide import decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import ActionStale, Event, Submitted
from sluice.core.model import Decision, TaskStatus, ToolCall, ToolSpec
from sluice.core.step import fold
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.tools import ToolCallFailed, ToolRegistry
from sluice.tools.mcp import MCPToolSource
from sluice.worker.pump import Worker

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, make_write_client
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.mockjira.http import asgi_app
from lockkeeper.tools.mcp_binding import mcp_registry, mcp_tool_source
from lockkeeper.tools.registry import build_registry

pytestmark = pytest.mark.mcp

TASK = "t1"
EMAIL = "svc@example.com"
TOKEN = "t"
KERNEL = KernelConfig(binding_key=b"x" * 32, execute_timeout_ms=20_000)
READ_ONLY_TOOLS = ["get_issue", "search_issues"]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class _Served:
    def __init__(self, mock: MockJira, url: str) -> None:
        self.mock = mock
        self.url = url


@pytest.fixture
def serve() -> Iterator[Callable[[], _Served]]:
    """Serve a fresh mock over HTTP on a free port; every server stops at teardown."""
    running: list[tuple[uvicorn.Server, threading.Thread]] = []

    def start() -> _Served:
        mock = MockJira(_now_ms)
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
        return _Served(mock, f"http://127.0.0.1:{port}")

    try:
        yield start
    finally:
        for server, thread in running:
            server.should_exit = True
            thread.join(timeout=10)


def _config_for(served: _Served, tmp_path: Path) -> tuple[LockkeeperConfig, Path]:
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8").replace(
        'site_url = "https://mock.atlassian.net"', f'site_url = "{served.url}"'
    )
    path = tmp_path / "lockkeeper.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path), path


def _gateway(cfg: LockkeeperConfig, url: str) -> JiraGateway:
    return JiraGateway(
        JiraClient(url, EMAIL, TOKEN), cfg, write_client=make_write_client(url, EMAIL, TOKEN)
    )


def _server_command(url: str, config: Path, *extra: str) -> tuple[str, list[str]]:
    # MCPToolSource passes its child only a minimal environment, so `env` carries the JIRA_* vars.
    args = [
        f"JIRA_BASE_URL={url}",
        f"JIRA_EMAIL={EMAIL}",
        f"JIRA_API_TOKEN={TOKEN}",
        sys.executable,
        "-m",
        "lockkeeper.mcp_server",
        "--config",
        str(config),
        *extra,
    ]
    return "env", args


def _mcp(
    served: _Served, tmp_path: Path, *extra: str
) -> tuple[LockkeeperConfig, AbstractContextManager[ToolRegistry]]:
    cfg, path = _config_for(served, tmp_path)
    command, args = _server_command(served.url, path, *extra)
    return cfg, mcp_registry(cfg, _gateway(cfg, served.url), command=command, args=args)


class _Sink:
    def __init__(self) -> None:
        self.requests: list[RequestApproval] = []

    def request(self, task_id: str, effect: RequestApproval) -> None:
        self.requests.append(effect)

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        return None


class _Clock:
    def now_ms(self) -> int:
        return _now_ms()


SCRIPT = [
    ModelReply("", (ToolCall("r1", "search_issues", {"jql": "project = WEB", "limit": 5}),), 1, 1),
    ModelReply(
        "",
        (
            ToolCall(
                "w1",
                "create_issue",
                {"project": "WEB", "issue_type": "Task", "summary": "Parity check"},
            ),
            ToolCall("w2", "update_fields", {"key": "WEB-2", "priority": "Low"}),
        ),
        1,
        1,
    ),
    ModelReply("finished", (), 1, 1),
]


class _Run:
    def __init__(self, registry: ToolRegistry) -> None:
        self.store = MemoryStore()
        self.approvals = MemoryApprovals()
        self.sink = _Sink()
        self.store.create_task(Submitted("s1", 0, TASK, "do it", "m", registry.specs()))
        self.worker = Worker(
            worker_id="w",
            store=self.store,
            cfg=KERNEL,
            model=ScriptedModel(SCRIPT),
            tools=registry,
            approvals=self.approvals,
            authorize=lambda approver, action: True,
            approval_sink=self.sink,
            notify_sink=self.sink,
            clock=_Clock(),
        )

    def events(self) -> list[Event]:
        return [se.event for se in self.store.read(TASK)]

    def to_approval(self) -> None:
        assert self.worker.run(TASK).status is TaskStatus.AWAITING_APPROVAL

    def approve(self) -> None:
        state = fold(TASK, self.events(), KERNEL)
        decide(
            store=self.store,
            registry=self.approvals,
            cfg=KERNEL,
            task_id=TASK,
            plan_hash=state.plan_hash or "",
            approver="dana",
            decision=Decision.APPROVE,
            now_ms=_now_ms(),
        )

    def finish(self) -> TaskStatus:
        return self.worker.run(TASK).status


def _run_to_end(registry: ToolRegistry) -> TaskStatus:
    run = _Run(registry)
    run.to_approval()
    run.approve()
    return run.finish()


def test_both_transports_reach_the_same_end_state(
    serve: Callable[[], _Served], tmp_path: Path
) -> None:
    local = serve()
    cfg, _ = _config_for(local, tmp_path)
    assert _run_to_end(build_registry(_gateway(cfg, local.url))) is TaskStatus.DONE

    remote = serve()
    _, ctx = _mcp(remote, tmp_path)
    with ctx as registry:
        assert _run_to_end(registry) is TaskStatus.DONE

    assert len(remote.mock.issues) == len(local.mock.issues)
    assert any(i.summary == "Parity check" for i in remote.mock.issues.values())
    assert remote.mock.issues["WEB-2"].priority == "Low"
    assert remote.mock.snapshot() == local.mock.snapshot()


def test_model_facing_tool_specs_are_identical(
    serve: Callable[[], _Served], tmp_path: Path
) -> None:
    local = serve()
    cfg, _ = _config_for(local, tmp_path)
    expected: tuple[ToolSpec, ...] = build_registry(_gateway(cfg, local.url)).specs()
    _, ctx = _mcp(serve(), tmp_path)
    with ctx as registry:
        assert registry.specs() == expected
    assert "idempotency_key" not in str([s.input_schema for s in expected])


def test_stale_target_surfaces_as_action_stale(
    serve: Callable[[], _Served], tmp_path: Path
) -> None:
    remote = serve()
    _, ctx = _mcp(remote, tmp_path)
    with ctx as registry:
        run = _Run(registry)
        run.to_approval()
        run.approve()
        remote.mock.faults.add(
            Fault("concurrent_edit", "GET", r"/rest/api/3/issue/WEB-2", edit={"priority": "High"})
        )
        run.finish()
        events = run.events()
    assert any(isinstance(e, ActionStale) for e in events)
    assert remote.mock.issues["WEB-2"].priority == "High"
    assert not [w for w in remote.mock.writes if w.actor == "lockkeeper" and w.method == "PUT"]


@contextmanager
def _source(served: _Served, tmp_path: Path, *extra: str) -> Iterator[MCPToolSource]:
    cfg, path = _config_for(served, tmp_path)
    command, args = _server_command(served.url, path, *extra)
    with mcp_tool_source(cfg, _gateway(cfg, served.url), command=command, args=args) as source:
        yield source


def test_read_only_mode_lists_three_tools(serve: Callable[[], _Served], tmp_path: Path) -> None:
    with _source(serve(), tmp_path, "--read-only") as source:
        names = sorted(d.name for d in source.tool_defs())
    assert names == READ_ONLY_TOOLS  # search_kb is absent: there is no kb directory here


def test_read_only_server_does_not_match_the_full_registry(
    serve: Callable[[], _Served], tmp_path: Path
) -> None:
    _, ctx = _mcp(serve(), tmp_path, "--read-only")
    with pytest.raises(ValueError, match="create_issue"), ctx:
        pass


def test_server_refuses_restricted_issue(serve: Callable[[], _Served], tmp_path: Path) -> None:
    with _source(serve(), tmp_path) as source, pytest.raises(ToolCallFailed) as info:
        source.call("get_issue", {"key": "HR-1"})
    assert "restricted" in info.value.message


def test_write_tool_schema_carries_the_key_and_binding_fields(
    serve: Callable[[], _Served], tmp_path: Path
) -> None:
    with _source(serve(), tmp_path) as source:
        defs: dict[str, Any] = {d.name: d for d in source.tool_defs()}
    props = defs["update_fields"].input_schema["properties"]
    assert {"idempotency_key", "target_ref", "expected_version", "key"} <= set(props)
    assert "idempotency_key" not in defs["search_issues"].input_schema["properties"]
