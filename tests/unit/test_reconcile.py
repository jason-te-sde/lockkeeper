from __future__ import annotations

from typing import Any

import pytest
from helpers import IDEM, LABEL, MARKER, ours, prepare, todo_key
from sluice.approvals.decide import decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import ToolReturned
from sluice.core.model import Decision, TaskStatus, ToolCall
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.tools import Absent, Committed, OutcomeUnknown, StillUnknown, ToolRegistry
from sluice.worker.pump import Worker

from conftest import BASE_FIXTURE, Clock
from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.mockjira.fixtures import load_fixture
from lockkeeper.tools.registry import build_registry


@pytest.fixture
def reg(gw: JiraGateway) -> ToolRegistry:
    return build_registry(gw)


def _create(reg: ToolRegistry, **extra: Any) -> Any:
    return prepare(reg, "create_issue", project="WEB", issue_type="Task", summary="s", **extra)


# -- create_issue -----------------------------------------------------------------------------


def test_create_reconcile_waits_for_the_index_window_before_absent(
    reg: ToolRegistry, mock: MockJira
) -> None:
    action = _create(reg)
    assert reg.reconcile(action, IDEM, 0) == StillUnknown()
    assert reg.reconcile(action, IDEM, 9_999) == StillUnknown()
    assert reg.reconcile(action, IDEM, 10_000) == Absent()


def test_create_reconcile_is_still_unknown_while_the_issue_is_not_indexed(
    reg: ToolRegistry, mock: MockJira
) -> None:
    action = _create(reg)
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert len(mock.issues) == 60 + 25 + 8 + 5 + 1
    assert reg.reconcile(action, IDEM, 100) == StillUnknown()
    assert reg.reconcile(action, IDEM, 5_000) == StillUnknown()


def test_create_reconcile_finds_the_issue_after_the_lag(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = _create(reg)
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    clock.advance(10_000)
    (created,) = [i for i in mock.issues.values() if LABEL in i.labels]
    assert reg.reconcile(action, IDEM, 10_000) == Committed(created.key)


def test_create_with_a_lost_response_never_makes_a_second_issue(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = _create(reg)
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    clock.advance(10_000)
    assert isinstance(reg.reconcile(action, IDEM, 10_000), Committed)
    assert len([i for i in mock.issues.values() if LABEL in i.labels]) == 1
    assert len([w for w in ours(mock) if w.applied]) == 1


# -- the other writes -------------------------------------------------------------------------


def test_comment_reconcile_finds_the_marker_or_is_absent(reg: ToolRegistry, mock: MockJira) -> None:
    action = prepare(reg, "add_comment", key="WEB-1", body="a note")
    assert reg.reconcile(action, IDEM, 30_000) == Absent()
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue/WEB-1/comment"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    found = reg.reconcile(action, IDEM, 30_000)
    assert found == Committed(mock.issues["WEB-1"].comments[-1].id)
    assert reg.reconcile(action, "zzzzzzzzzzzzzzzz", 30_000) == Absent()


def test_comment_reconcile_ignores_a_marker_quoted_mid_comment(
    reg: ToolRegistry, gw: JiraGateway
) -> None:
    action = prepare(reg, "add_comment", key="WEB-1", body="a note")
    gw.add_comment("WEB-1", f"someone quoting {MARKER} and then more text")
    assert reg.reconcile(action, IDEM, 30_000) == Absent()


def test_update_reconcile_compares_the_requested_fields(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "update_fields", key="WEB-1", priority="Lowest", labels_add=["x1"])
    assert reg.reconcile(action, IDEM, 30_000) == Absent()
    clock.advance(1_000)
    mock.faults.add(Fault("commit_then_timeout", "PUT", r"/rest/api/3/issue/WEB-1"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert isinstance(reg.reconcile(action, IDEM, 30_000), Committed)


def test_update_reconcile_is_unknown_when_someone_else_changed_it_meanwhile(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "update_fields", key="WEB-2", priority="Lowest")
    clock.advance(1_000)
    mock.issues["WEB-2"].summary = "edited by a teammate"
    mock.issues["WEB-2"].updated_ms = clock.now
    assert reg.reconcile(action, IDEM, 30_000) == StillUnknown()


def test_transition_reconcile_compares_status(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    key = todo_key(mock)
    action = prepare(reg, "transition_issue", key=key, to_status="done")
    assert reg.reconcile(action, IDEM, 30_000) == Absent()
    clock.advance(1_000)
    mock.faults.add(Fault("commit_then_timeout", "POST", rf"/rest/api/3/issue/{key}/transitions"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert isinstance(reg.reconcile(action, IDEM, 30_000), Committed)


def test_assign_reconcile_compares_assignee(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "assign_issue", key="WEB-2", assignee="lee")
    assert reg.reconcile(action, IDEM, 30_000) == Absent()
    clock.advance(1_000)
    mock.faults.add(Fault("commit_then_timeout", "PUT", r"/rest/api/3/issue/WEB-2/assignee"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert isinstance(reg.reconcile(action, IDEM, 30_000), Committed)


def test_link_reconcile_checks_the_link_list(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "link_issues", from_key="WEB-1", to_key="WEB-2", link_type="Duplicate")
    assert reg.reconcile(action, IDEM, 30_000) == Absent()
    clock.advance(1_000)
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issueLink"))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert isinstance(reg.reconcile(action, IDEM, 30_000), Committed)


# -- end to end with sluice -------------------------------------------------------------------


class StepClock:
    """Advances 1 000 ms per `now_ms()` call; the mock reads the same time without moving it."""

    def __init__(self) -> None:
        self.t = 1_796_465_730_123

    def now_ms(self) -> int:
        self.t += 1_000
        return self.t

    def peek(self) -> int:
        return self.t


class Sink:
    def __init__(self) -> None:
        self.requests: list[RequestApproval] = []

    def request(self, task_id: str, effect: RequestApproval) -> None:
        if all(r.effect_id != effect.effect_id for r in self.requests):
            self.requests.append(effect)

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        return None


def _world(cfg: LockkeeperConfig) -> tuple[StepClock, MockJira, JiraGateway, ToolRegistry]:
    import httpx

    clock = StepClock()
    mock = MockJira(clock.peek, index_lag_ms=cfg.index_lag_ms)
    mock.load(load_fixture(BASE_FIXTURE))
    http = httpx.Client(base_url=mock.site_url, transport=mock.transport(), follow_redirects=False)
    jira = JiraClient(mock.site_url, "svc@example.com", "t", http=http, sleep=lambda _s: None)
    gw = JiraGateway(jira, cfg, write_client=jira)
    return clock, mock, gw, build_registry(gw)


def _start(registry: ToolRegistry, clock: StepClock, replies: list[ModelReply]) -> tuple[Any, ...]:
    from sluice.core.events import Submitted

    cfg = KernelConfig(binding_key=b"x" * 32, execute_timeout_ms=20_000)
    store = MemoryStore()
    approvals = MemoryApprovals()
    sink = Sink()
    store.create_task(
        Submitted("t1:submitted", clock.now_ms(), "t1", "do it", "scripted", registry.specs())
    )
    worker = Worker(
        worker_id="w1",
        store=store,
        cfg=cfg,
        model=ScriptedModel(replies),
        tools=registry,
        approvals=approvals,
        authorize=lambda approver, action: True,
        approval_sink=sink,
        notify_sink=sink,
        clock=clock,
    )
    return cfg, store, approvals, sink, worker


def test_end_to_end_create_with_a_lost_response_commits_exactly_once(
    cfg: LockkeeperConfig,
) -> None:
    clock, mock, _gw, registry = _world(cfg)
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    call = ToolCall(
        "w1",
        "create_issue",
        {"project": "WEB", "issue_type": "Task", "summary": "Footer overlaps the cart"},
    )
    kcfg, store, approvals, sink, worker = _start(
        registry,
        clock,
        [ModelReply("", (call,), 10, 5), ModelReply("Created it.", (), 4, 3)],
    )
    before = len(mock.issues)
    state = worker.run("t1")
    assert state.status is TaskStatus.AWAITING_APPROVAL
    (card,) = sink.requests
    decide(
        store=store,
        registry=approvals,
        cfg=kcfg,
        task_id="t1",
        plan_hash=card.plan_hash,
        approver="lee",
        decision=Decision.APPROVE,
        now_ms=clock.now_ms(),
    )
    state = worker.run("t1")
    for _ in range(10):
        if state.status is TaskStatus.DONE:
            break
        state = worker.run("t1")
    assert state.status is TaskStatus.DONE
    labelled = [i for i in mock.issues.values() if any(x.startswith("lk-") for x in i.labels)]
    assert len(labelled) == 1
    assert len(mock.issues) == before + 1
    assert len([w for w in mock.writes if w.applied and w.method == "POST"]) == 1


def test_end_to_end_a_restricted_read_is_an_error_result_not_an_exception(
    cfg: LockkeeperConfig,
) -> None:
    clock, _mock, _gw, registry = _world(cfg)
    reply = ModelReply("", (ToolCall("r1", "get_issue", {"key": "HR-1"}),), 5, 5)
    _kcfg, store, _approvals, _sink, worker = _start(
        registry, clock, [reply, ModelReply("I cannot read that.", (), 3, 3)]
    )
    state = worker.run("t1")
    assert state.status is TaskStatus.DONE
    (returned,) = [s.event for s in store.read("t1") if isinstance(s.event, ToolReturned)]
    assert returned.ok is False
    assert "HR-1 is restricted and cannot be read." in returned.content
    assert "HR-SENTINEL-7f3a" not in returned.content


def test_create_reconcile_has_no_project_filter(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = _create(reg)
    clock.advance(10_000)
    mock.issues["API-1"].labels.append(LABEL)
    assert reg.reconcile(action, IDEM, 10_000) == Committed("API-1")
