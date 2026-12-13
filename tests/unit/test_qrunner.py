from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.model import Decision, ToolCall
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.worker.pump import LEASE_MARGIN_MS

from conftest import Clock
from direct_store import DirectWriteStore
from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway
from lockkeeper.kb import KnowledgeBase
from lockkeeper.meta import MemoryMeta
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.qrunner import QueueRunner
from lockkeeper.runner import RERUN_DELAY_MS, wake_at
from lockkeeper.runqueue import Claim, MemoryRunQueue
from lockkeeper.service import LEASE_TTL_MS, Lockkeeper

KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)
KB_DIR = __import__("pathlib").Path(__file__).resolve().parents[2] / "kb"
WAIT_S = 20.0


class FakeClock:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def now_ms(self) -> int:
        return self._clock()

    def advance_to(self, ms: int) -> None:
        self._clock.now = max(self._clock.now, ms)


def reply(*calls: ToolCall, text: str = "") -> ModelReply:
    return ModelReply(text, calls, 10, 5)


def create_call() -> ToolCall:
    return ToolCall(
        "w1", "create_issue", {"project": "WEB", "summary": "A new task", "issue_type": "Task"}
    )


def create_plan() -> list[ModelReply]:
    return [reply(create_call()), reply(text="Created it.")]


class SamePlanModel:
    """Answers every call with the same proposal; safe to share between threads."""

    provider = "same"

    def complete(self, *args: Any, **kwargs: Any) -> ModelReply:
        return reply(create_call())


class BoomModel:
    provider = "boom"

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret detail that must not be stored")


class Rig:
    def __init__(
        self,
        mock: MockJira,
        make_client: Callable[[MockJira], JiraClient],
        cfg: LockkeeperConfig,
        clock: Clock,
        replies: list[ModelReply],
        model: Any = None,
        worker_id: str = "lockkeeper",
        **runner_kw: Any,
    ) -> None:
        self.mock = mock
        self.clock = FakeClock(clock)
        self.store = DirectWriteStore()
        self.meta = MemoryMeta()
        self.queue = MemoryRunQueue(self.store)
        gateway = JiraGateway(make_client(mock), cfg, write_client=make_client(mock))
        self.hook: Callable[[str, Any], None] | None = None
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
            on_runnable=lambda task_id: self.queue.mark(task_id, self.clock.now_ms()),
            hook=lambda point, worker: self.hook(point, worker) if self.hook else None,
            worker_id=worker_id,
        )
        self.runner = self.new_runner(**runner_kw)

    def new_runner(self, **kw: Any) -> QueueRunner:
        return QueueRunner(self.lk, self.store, self.queue, self.clock, **kw)

    def approve(self, task_id: str) -> None:
        view = self.lk.view(task_id, "dana")
        self.lk.decide(task_id, "dana", view.plan_hash or "", Decision.APPROVE)

    def lifecycle(self, task_id: str) -> str:
        return self.lk.view(task_id, "dana").lifecycle


@pytest.fixture
def make_rig(
    mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> Iterator[Callable[..., Rig]]:
    rigs: list[Rig] = []

    def build(replies: list[ModelReply] | None = None, **kw: Any) -> Rig:
        rig = Rig(mock, make_client, cfg, clock, replies or [], **kw)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.runner.stop(timeout_s=2.0)


def wait_for(predicate: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


def test_run_once_runs_a_marked_task_to_its_approval(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    assert rig.runner.run_once() == 1
    assert rig.lifecycle(task_id) == "awaiting_approval"
    assert rig.queue.due_at(task_id) is None
    assert rig.runner.run_once() == 0


def test_a_decision_marks_the_task_and_run_once_executes_it(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    rig.approve(task_id)
    assert rig.runner.run_once() == 1
    assert rig.lifecycle(task_id) == "notified"
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


def test_a_mark_during_a_run_runs_the_task_again(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    claims: list[Claim] = []
    real_claim = rig.queue.claim

    def recording_claim(now_ms: int, hold_ms: int, limit: int) -> list[Claim]:
        got = real_claim(now_ms, hold_ms, limit)
        claims.extend(got)
        return got

    rig.queue.claim = recording_claim  # type: ignore[method-assign]
    task_id = rig.lk.submit("dana", "make a task")
    marked: list[int] = []

    def mark_once(point: str, worker: Any) -> None:
        if point == "before_append" and not marked:
            marked.append(1)
            rig.queue.mark(task_id, rig.clock.now_ms())

    rig.hook = mark_once
    rig.runner.run_once()
    assert rig.queue.due_at(task_id) == rig.clock.now_ms()
    assert rig.runner.run_once() == 1
    assert [c.gen for c in claims] == [1, 2]
    assert rig.lifecycle(task_id) == "awaiting_approval"


def test_a_lost_create_response_is_reconciled_through_queue_timers(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    before = len(mock.issues)
    rig.approve(task_id)
    for _ in range(50):
        rig.runner.run_once()
        if rig.lifecycle(task_id) == "notified":
            break
        due = rig.queue.due_at(task_id)
        assert due is not None
        rig.clock.advance_to(due)
    assert rig.lifecycle(task_id) == "notified"
    assert len(mock.issues) == before + 1
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


def test_a_task_held_by_a_dead_lease_is_taken_over_after_the_lease_expires(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    now = rig.clock.now_ms()
    lease = rig.store.acquire_lease(task_id, "dead-pod", now_ms=now, ttl_ms=LEASE_TTL_MS)
    assert lease is not None
    before = rig.lk.state(task_id).version

    assert rig.runner.run_once() == 1
    assert rig.lk.state(task_id).version == before
    assert rig.queue.due_at(task_id) == lease.expires_at

    rig.clock.advance_to(lease.expires_at + 1)
    assert rig.runner.run_once() == 1
    assert rig.lifecycle(task_id) == "awaiting_approval"


def test_a_run_that_stops_with_a_dispatched_action_is_rescheduled_not_parked(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    rig.approve(task_id)
    slowed: list[int] = []

    def stall(point: str, worker: Any) -> None:
        if point == "after_dispatch" and not slowed:
            slowed.append(1)
            rig.clock.advance_to(rig.clock.now_ms() + LEASE_MARGIN_MS + 1)

    rig.hook = stall
    now = rig.clock.now_ms()
    assert rig.runner.run_once() == 1
    assert rig.lifecycle(task_id) != "notified"
    due = rig.queue.due_at(task_id)
    assert due is not None
    assert due <= rig.clock.now_ms() + RERUN_DELAY_MS
    assert due > now

    for _ in range(20):
        if rig.lifecycle(task_id) == "notified":
            break
        rig.clock.advance_to(rig.queue.due_at(task_id) or rig.clock.now_ms())
        rig.runner.run_once()
    assert rig.lifecycle(task_id) == "notified"
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


def test_a_run_that_ends_on_an_expired_unreleased_lease_is_rescheduled(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    rig.approve(task_id)
    dead = rig.store.acquire_lease(
        task_id, "dead-pod", now_ms=rig.clock.now_ms(), ttl_ms=LEASE_TTL_MS
    )
    assert dead is not None
    rig.clock.advance_to(dead.expires_at + 1)
    state = rig.lk.state(task_id)
    wake = wake_at(rig.lk, rig.store, rig.clock, task_id, state)
    assert wake is not None
    assert wake <= rig.clock.now_ms() + RERUN_DELAY_MS


def test_a_task_awaiting_approval_is_parked_after_its_run(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    assert rig.lifecycle(task_id) == "awaiting_approval"
    assert rig.queue.due_at(task_id) is None
    rig.clock.advance_to(rig.clock.now_ms() + 10 * RERUN_DELAY_MS)
    assert rig.runner.run_once() == 0


def test_failures_back_off_then_retry_slowly_and_never_drop_the_row(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(model=BoomModel())
    task_id = rig.lk.submit("dana", "make a task")
    offsets: list[int] = []
    for _ in range(8):
        now = rig.clock.now_ms()
        assert rig.runner.run_once() == 1
        due = rig.queue.due_at(task_id)
        assert due is not None
        offsets.append((due - now) // 1000)
        rig.clock.advance_to(due)
    assert offsets == [2, 4, 8, 16, 30, 300, 300, 300]
    errors = [n for n in rig.meta.notifications(task_id) if n.kind == "runner_error"]
    assert len(errors) == 8
    assert {n.text for n in errors} == {"RuntimeError"}


def test_sweep_marks_a_task_whose_decision_mark_was_lost(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    assert rig.runner.sweep_once() == 0
    rig.lk._on_runnable = None
    rig.approve(task_id)
    assert rig.queue.due_at(task_id) is None
    assert rig.runner.sweep_once() == 1
    assert rig.runner.run_once() == 1
    assert rig.lifecycle(task_id) == "notified"


def test_two_runners_on_one_queue_never_run_a_task_at_once(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(model=SamePlanModel())
    inside: set[str] = set()
    guard = threading.Lock()
    overlaps: list[str] = []
    real_run = rig.lk.run

    def run(task_id: str) -> Any:
        with guard:
            if task_id in inside:
                overlaps.append(task_id)
            inside.add(task_id)
        try:
            time.sleep(0.002)
            return real_run(task_id)
        finally:
            with guard:
                inside.discard(task_id)

    rig.lk.run = run  # type: ignore[method-assign]
    other = rig.new_runner(threads=3, poll_s=0.005)
    rig.runner = rig.new_runner(threads=3, poll_s=0.005)
    task_ids = [rig.lk.submit("dana", f"task {i}") for i in range(20)]
    rig.runner.start()
    other.start()
    try:
        wait_for(
            lambda: all(rig.lifecycle(t) == "awaiting_approval" for t in task_ids),
            "all tasks to reach approval",
        )
    finally:
        other.stop(timeout_s=5.0)
        rig.runner.stop(timeout_s=5.0)
    assert overlaps == []


def test_stop_finishes_the_running_task_and_claims_nothing_after(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(create_plan(), threads=1, poll_s=0.005)
    task_id = rig.lk.submit("dana", "make a task")
    entered = threading.Event()
    release = threading.Event()

    def block(point: str, worker: Any) -> None:
        if point == "before_append" and not entered.is_set():
            entered.set()
            assert release.wait(WAIT_S)

    rig.hook = block
    rig.runner.start()
    assert entered.wait(WAIT_S)
    assert rig.runner.running == 1
    assert not rig.runner.stopping

    stopper = threading.Thread(target=rig.runner.stop, kwargs={"timeout_s": WAIT_S})
    stopper.start()
    wait_for(lambda: rig.runner.stopping, "stopping to flip")
    assert stopper.is_alive()
    release.set()
    stopper.join(WAIT_S)
    assert not stopper.is_alive()
    assert rig.runner.running == 0
    assert rig.lifecycle(task_id) == "awaiting_approval"

    later = rig.lk.submit("dana", "another")
    time.sleep(0.1)
    assert rig.queue.due_at(later) is not None
    assert rig.lk.state(later).version == 1


def test_worker_id_is_written_into_the_lease(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(create_plan(), worker_id="pod-a")
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.run_once()
    rig.approve(task_id)
    seen: list[str] = []

    def peek(point: str, worker: Any) -> None:
        if point == "before_dispatch":
            lease = rig.store.lease(task_id)
            assert lease is not None
            seen.append(lease.worker_id)

    rig.hook = peek
    rig.runner.run_once()
    assert seen == ["pod-a"]


def test_a_second_stop_waits_no_longer_than_the_first_stops_deadline(
    make_rig: Callable[..., Rig],
) -> None:
    # The worker drains once, then closing the runner stops it again: that must not wait anew.
    rig = make_rig(create_plan(), threads=1, poll_s=0.005)
    rig.lk.submit("dana", "make a task")
    entered = threading.Event()
    release = threading.Event()

    def block(point: str, worker: Any) -> None:
        if point == "before_append" and not entered.is_set():
            entered.set()
            assert release.wait(WAIT_S)

    rig.hook = block
    rig.runner.start()
    try:
        assert entered.wait(WAIT_S)
        rig.runner.stop(timeout_s=0.05)
        started = time.monotonic()
        rig.runner.stop(timeout_s=WAIT_S)
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
