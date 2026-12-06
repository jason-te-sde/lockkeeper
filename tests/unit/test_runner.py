from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.model import Decision, TaskStatus, ToolCall
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore

from conftest import Clock
from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import MemoryMeta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.runner import Runner
from lockkeeper.service import Lockkeeper

KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)
KB_DIR = __import__("pathlib").Path(__file__).resolve().parents[2] / "kb"


class FakeClock:
    """A settable clock usable as the service clock and the mock's clock."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now_ms(self) -> int:
        return self._clock()

    def advance_to(self, ms: int) -> None:
        self._clock.now = max(self._clock.now, ms)


def reply(*calls: ToolCall, text: str = "") -> ModelReply:
    return ModelReply(text, calls, 10, 5)


class Rig:
    def __init__(
        self,
        mock: MockJira,
        make_client: Callable[[MockJira], JiraClient],
        cfg: LockkeeperConfig,
        clock: Clock,
        replies: list[ModelReply],
        model: Any = None,
    ) -> None:
        self.mock = mock
        self.clock = FakeClock(clock)
        self.store = MemoryStore()
        self.meta = MemoryMeta()
        gateway = JiraGateway(make_client(mock), cfg, write_client=make_client(mock))
        self.lk = Lockkeeper(
            cfg=cfg,
            kernel=KERNEL,
            store=self.store,
            approvals=MemoryApprovals(),
            meta=self.meta,
            gateway=gateway,
            kb=KnowledgeBase.load(KB_DIR),
            model=model or ScriptedModel(replies),
            clock=self.clock,
            on_runnable=lambda task_id: self.runner.enqueue(task_id),
        )
        self.runner = Runner(self.lk, self.store, self.clock)


def create_plan() -> list[ModelReply]:
    return [
        reply(
            ToolCall(
                "w1",
                "create_issue",
                {"project": "WEB", "summary": "A new task", "issue_type": "Task"},
            )
        ),
        reply(text="Created it."),
    ]


@pytest.fixture
def make_rig(
    mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> Callable[..., Rig]:
    def build(replies: list[ModelReply], **kw: Any) -> Rig:
        return Rig(mock, make_client, cfg, clock, replies, **kw)

    return build


def approve(rig: Rig, task_id: str) -> None:
    view = rig.lk.view(task_id, "dana")
    rig.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)
    rig.runner.enqueue(task_id)


def test_drain_runs_a_submitted_task_to_its_approval(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    assert rig.lk.view(task_id, "dana").lifecycle == "awaiting_approval"


def test_a_lost_create_response_is_reconciled_through_timers_to_exactly_one_issue(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    before = len(mock.issues)
    approve(rig, task_id)
    rig.runner.drain()

    assert rig.lk.view(task_id, "dana").lifecycle == "notified"
    assert len(mock.issues) == before + 1
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


def test_recover_enqueues_only_tasks_that_are_not_finished(make_rig: Callable[..., Rig]) -> None:
    plan = create_plan()
    rig = make_rig([plan[0], plan[0], plan[1]])
    waiting = rig.lk.submit("dana", "one")
    finished = rig.lk.submit("dana", "two")
    rig.runner.drain()
    approve(rig, finished)
    rig.runner.drain()
    assert rig.lk.state(finished).status is TaskStatus.DONE
    assert rig.lk.state(waiting).status is TaskStatus.AWAITING_APPROVAL

    fresh = Runner(rig.lk, rig.store, rig.clock)
    assert fresh.recover() == 1


def test_recover_returns_one_for_a_task_left_executing(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    def crash(point: str, worker: Any) -> None:
        if point == "after_dispatch":
            raise SystemExit

    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    approve(rig, task_id)
    rig.lk._hook = crash
    with pytest.raises(SystemExit):
        rig.lk.run(task_id)
    rig.lk._hook = None
    assert rig.lk.state(task_id).status is TaskStatus.EXECUTING

    fresh = Runner(rig.lk, rig.store, rig.clock)
    assert fresh.recover() == 1


def test_a_task_held_by_a_dead_lease_is_retried_when_the_lease_expires(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    def crash(point: str, worker: Any) -> None:
        if point == "after_dispatch":
            raise SystemExit

    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    approve(rig, task_id)
    rig.lk._hook = crash
    with pytest.raises(SystemExit):
        rig.lk.run(task_id)
    rig.lk._hook = None

    fresh = Runner(rig.lk, rig.store, rig.clock)
    assert fresh.recover() == 1
    fresh.drain()
    assert rig.lk.view(task_id, "dana").lifecycle == "notified"
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


class BoomModel:
    provider = "boom"

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret detail that must not be stored")


def test_a_run_error_is_recorded_without_its_message(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([], model=BoomModel())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    (note,) = rig.meta.notifications(task_id)
    assert note.kind == "runner_error"
    assert note.text == "RuntimeError"


def test_threads_run_tasks_and_survive_an_error(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([], model=BoomModel())
    rig.runner = Runner(rig.lk, rig.store, rig.clock, threads=2)
    rig.runner.start()
    try:
        first = rig.lk.submit("dana", "one")
        second = rig.lk.submit("dana", "two")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (
            rig.meta.notifications(first) and rig.meta.notifications(second)
        ):
            time.sleep(0.01)
        assert rig.meta.notifications(first)[0].kind == "runner_error"
        assert rig.meta.notifications(second)[0].kind == "runner_error"
        assert threading.active_count() >= 3
    finally:
        rig.runner.stop()


def test_stop_joins_the_threads(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    runner = Runner(rig.lk, rig.store, rig.clock, threads=2)
    before = threading.active_count()
    runner.start()
    assert threading.active_count() == before + 2
    runner.stop()
    assert threading.active_count() == before


def test_the_same_task_is_never_run_by_two_threads_at_once(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    inside = 0
    peak = 0
    lock = threading.Lock()
    real = rig.lk.run

    def slow(task: str) -> Any:
        nonlocal inside, peak
        with lock:
            inside += 1
            peak = max(peak, inside)
        time.sleep(0.05)
        try:
            return real(task)
        finally:
            with lock:
                inside -= 1

    rig.lk.run = slow  # type: ignore[assignment]
    runner = Runner(rig.lk, rig.store, rig.clock, threads=3)
    runner.start()
    try:
        for _ in range(5):
            runner.enqueue(task_id)
        time.sleep(0.5)
    finally:
        runner.stop()
    assert peak == 1
