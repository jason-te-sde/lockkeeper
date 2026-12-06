"""The MCP transport must reach the same end state as the in-process tool registry."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sluice.approvals.decide import decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import ActionStale, Event, Submitted
from sluice.core.model import JSON, Action, Decision, TaskStatus, ToolCall, ToolSpec
from sluice.core.step import fold
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.tools import (
    ActionRefused,
    OutcomeUnknown,
    TargetChanged,
    ToolCallFailed,
    ToolRegistry,
)
from sluice.tools.mcp import MCPToolSource
from sluice.worker.pump import Worker

from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.mcp_server import LockkeeperServer, main
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.tools.mcp_binding import mcp_tool_source
from lockkeeper.tools.registry import build_registry
from lockkeeper.tools.writes import WRITE_SPECS, UpdateFieldsArgs
from mcp_support import (
    EMAIL,
    TOKEN,
    Served,
    config_for,
    credentials_file,
    gateway,
    mcp,
    now_ms,
    server_command,
)

pytestmark = pytest.mark.mcp

TASK = "t1"
KERNEL = KernelConfig(binding_key=b"x" * 32, execute_timeout_ms=20_000)
READ_ONLY_TOOLS = ["get_issue", "search_issues"]


class _Sink:
    def __init__(self) -> None:
        self.requests: list[RequestApproval] = []

    def request(self, task_id: str, effect: RequestApproval) -> None:
        self.requests.append(effect)

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        return None


class _Clock:
    def now_ms(self) -> int:
        return now_ms()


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
            now_ms=now_ms(),
        )

    def finish(self) -> TaskStatus:
        return self.worker.run(TASK).status


def _run_to_end(registry: ToolRegistry) -> TaskStatus:
    run = _Run(registry)
    run.to_approval()
    run.approve()
    return run.finish()


def test_both_transports_reach_the_same_end_state(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    local = serve()
    cfg, _ = config_for(local, tmp_path)
    assert _run_to_end(build_registry(gateway(cfg, local.url))) is TaskStatus.DONE

    remote = serve()
    _, ctx = mcp(remote, tmp_path)
    with ctx as registry:
        assert _run_to_end(registry) is TaskStatus.DONE

    assert len(remote.mock.issues) == len(local.mock.issues)
    assert any(i.summary == "Parity check" for i in remote.mock.issues.values())
    assert remote.mock.issues["WEB-2"].priority == "Low"
    assert remote.mock.snapshot() == local.mock.snapshot()


def test_model_facing_tool_specs_are_identical(serve: Callable[[], Served], tmp_path: Path) -> None:
    local = serve()
    cfg, _ = config_for(local, tmp_path)
    expected: tuple[ToolSpec, ...] = build_registry(gateway(cfg, local.url)).specs()
    _, ctx = mcp(serve(), tmp_path)
    with ctx as registry:
        assert registry.specs() == expected
    assert "idempotency_key" not in str([s.input_schema for s in expected])


def test_edit_after_approval_ends_in_action_stale(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    # The fault fires on the worker's own version read, so this is the worker-side path; the
    # server's STALE: encoding is covered by the direct-execute tests below.
    remote = serve()
    _, ctx = mcp(remote, tmp_path)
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
def _source(
    served: Served, tmp_path: Path, *extra: str, writes: bool = True
) -> Iterator[MCPToolSource]:
    cfg, path = config_for(served, tmp_path)
    command, args = server_command(served, tmp_path, path, *extra, writes=writes)
    with mcp_tool_source(cfg, gateway(cfg, served.url), command=command, args=args) as source:
        yield source


def test_the_default_server_lists_only_the_read_tools(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    with _source(serve(), tmp_path, writes=False) as source:
        names = sorted(d.name for d in source.tool_defs())
    assert names == READ_ONLY_TOOLS  # search_kb is absent: there is no kb directory here


def test_allow_writes_lists_every_tool(serve: Callable[[], Served], tmp_path: Path) -> None:
    with _source(serve(), tmp_path, "--allow-writes", writes=False) as source:
        names = {d.name for d in source.tool_defs()}
    assert {s.name for s in WRITE_SPECS} <= names


def test_read_only_server_does_not_match_the_full_registry(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    _, ctx = mcp(serve(), tmp_path, writes=False)
    with pytest.raises(ValueError, match="create_issue"), ctx:
        pass


def test_server_refuses_restricted_issue(serve: Callable[[], Served], tmp_path: Path) -> None:
    with _source(serve(), tmp_path) as source, pytest.raises(ToolCallFailed) as info:
        source.call("get_issue", {"key": "HR-1"})
    assert "restricted" in info.value.message


def test_write_tool_schema_carries_the_key_and_binding_fields(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    with _source(serve(), tmp_path) as source:
        defs: dict[str, Any] = {d.name: d for d in source.tool_defs()}
    props = defs["update_fields"].input_schema["properties"]
    assert {"idempotency_key", "target_ref", "expected_version", "key"} <= set(props)
    assert "idempotency_key" not in defs["search_issues"].input_schema["properties"]


def _update_action(mock: MockJira, key: str = "WEB-2") -> Action:
    args = UpdateFieldsArgs(key=key, priority="Low").model_dump(mode="json", by_alias=True)
    spec = next(s for s in WRITE_SPECS if s.name == "update_fields")
    return Action("c1", "update_fields", args, spec.target(args), mock.issues[key].updated)


def _raw(action: Action, key: str = "idem-0123456789") -> dict[str, JSON]:
    return {
        **action.args,
        "idempotency_key": key,
        "target_ref": action.target_ref,
        "expected_version": action.target_version,
    }


def test_credentials_never_appear_in_the_command_line(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    served = serve()
    cfg, path = config_for(served, tmp_path)
    command, args = server_command(served, tmp_path, path)
    assert TOKEN not in " ".join([command, *args])
    assert EMAIL not in " ".join([command, *args])
    with mcp_tool_source(cfg, gateway(cfg, served.url), command=command, args=args) as source:
        assert "WEB-1" in source.call("get_issue", {"key": "WEB-1"})


def testcredentials_file_must_be_private(
    serve: Callable[[], Served], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    served = serve()
    _, path = config_for(served, tmp_path)
    creds = credentials_file(served, tmp_path, mode=0o644)
    assert main(["--config", str(path), "--credentials-file", str(creds)]) == 2
    err = capsys.readouterr().err
    assert "0600" in err
    assert TOKEN not in err


def test_missingcredentials_file_is_refused(
    serve: Callable[[], Served], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, path = config_for(serve(), tmp_path)
    assert main(["--config", str(path), "--credentials-file", str(tmp_path / "absent")]) == 2
    assert "cannot be read" in capsys.readouterr().err


def test_refused_write_is_encoded_and_decoded(serve: Callable[[], Served], tmp_path: Path) -> None:
    served = serve()
    with _source(served, tmp_path) as source, pytest.raises(ToolCallFailed) as raw:
        source.call("update_fields", _raw(_update_action(served.mock, "HR-1")))
    assert raw.value.message.startswith("REFUSED:")
    mismatch = dataclasses.replace(_update_action(served.mock), target_ref="issue:WEB-3")
    with _source(served, tmp_path) as source, pytest.raises(ToolCallFailed) as raw:
        source.call("update_fields", _raw(mismatch))
    assert raw.value.message.startswith("REFUSED:")
    _, ctx = mcp(served, tmp_path)
    with ctx as registry:
        with pytest.raises(ActionRefused):
            registry.execute(_update_action(served.mock, "HR-1"), "idem-0123456789")
        with pytest.raises(ActionRefused):
            registry.execute(mismatch, "idem-0123456789")
    assert not [w for w in served.mock.writes if w.actor == "lockkeeper"]


def test_stale_version_is_encoded_and_decoded(serve: Callable[[], Served], tmp_path: Path) -> None:
    served = serve()
    action = _update_action(served.mock)
    served.mock.faults.add(
        Fault("concurrent_edit", "GET", r"/rest/api/3/issue/WEB-2", edit={"priority": "High"})
    )
    with _source(served, tmp_path) as source, pytest.raises(ToolCallFailed) as raw:
        source.call("update_fields", _raw(action))
    current = served.mock.issues["WEB-2"].updated
    assert current != action.target_version
    assert raw.value.message == f"STALE:{current}"

    stale = dataclasses.replace(action, target_version="1999-01-01T00:00:00.000+0000")
    _, ctx = mcp(served, tmp_path)
    with ctx as registry, pytest.raises(TargetChanged) as info:
        registry.execute(stale, "idem-0123456789")
    assert info.value.current_version == served.mock.issues["WEB-2"].updated
    assert not [w for w in served.mock.writes if w.actor == "lockkeeper" and w.method == "PUT"]


def test_ambiguous_write_failure_is_outcome_unknown(
    serve: Callable[[], Served], tmp_path: Path
) -> None:
    served = serve()
    action = _update_action(served.mock)
    fault = Fault("error_500", "PUT", r"/rest/api/3/issue/WEB-2", times=2)
    served.mock.faults.add(fault)
    with _source(served, tmp_path) as source, pytest.raises(ToolCallFailed) as raw:
        source.call("update_fields", _raw(action))
    assert raw.value.message.startswith("OUTCOME_UNKNOWN:")
    _, ctx = mcp(served, tmp_path)
    with ctx as registry, pytest.raises(OutcomeUnknown):
        registry.execute(action, "idem-0123456789")


def test_unexpected_server_error_forwards_only_the_type_name(
    gw: JiraGateway, mock: MockJira
) -> None:
    def boom(gw: JiraGateway, action: Action, key: str) -> str:
        raise RuntimeError("HR-1 secret summary at https://elsewhere.example/x")

    server = LockkeeperServer(gw, None, read_only=False)
    spec = dataclasses.replace(
        next(s for s in WRITE_SPECS if s.name == "update_fields"), execute=boom
    )
    result = server._write(spec, _raw(_update_action(mock)))
    assert result.is_error
    assert result.content[0].text == "OUTCOME_UNKNOWN: RuntimeError"  # type: ignore[union-attr]
