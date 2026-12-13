from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.events import ApprovalDecided
from sluice.core.model import Decision, TaskStatus, ToolCall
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
        self.store = DirectWriteStore()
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


def test_a_run_that_stops_with_a_dispatched_action_is_run_again(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    approve(rig, task_id)
    slowed: list[int] = []

    def stall(point: str, worker: Any) -> None:
        if point == "after_dispatch" and not slowed:
            slowed.append(1)
            rig.clock.advance_to(rig.clock.now_ms() + LEASE_MARGIN_MS + 1)

    rig.lk._hook = stall
    rig.runner.drain()
    assert slowed
    assert rig.lk.state(task_id).status is TaskStatus.DONE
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
    first = rig.meta.notifications(task_id)[0]
    assert first.kind == "runner_error"
    assert first.text == "RuntimeError"
    assert all("secret detail" not in n.text for n in rig.meta.notifications(task_id))


def flaky(rig: Rig, failures: int) -> list[int]:
    """Make `run` raise `failures` times (all the time when negative); count the calls."""
    calls: list[int] = []
    real = rig.lk.run

    def run(task: str) -> Any:
        calls.append(1)
        if failures < 0 or len(calls) <= failures:
            raise RuntimeError("transient detail")
        return real(task)

    rig.lk.run = run  # type: ignore[assignment]
    return calls


def test_a_run_that_fails_twice_is_retried_with_backoff_and_finishes(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig([reply(text="Nothing to do.")])
    calls = flaky(rig, 2)
    started = rig.clock.now_ms()
    task_id = rig.lk.submit("dana", "hello")
    rig.runner.drain()
    assert len(calls) == 3
    assert rig.lk.state(task_id).status is TaskStatus.DONE
    assert rig.clock.now_ms() - started == (2 + 4) * 1000
    kinds = [(n.kind, n.text) for n in rig.meta.notifications(task_id) if n.kind == "runner_error"]
    assert kinds == [("runner_error", "RuntimeError")] * 2


def test_a_run_that_always_fails_gives_up_after_six_attempts(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig([])
    calls = flaky(rig, -1)
    started = rig.clock.now_ms()
    task_id = rig.lk.submit("dana", "hello")
    rig.runner.drain()
    assert len(calls) == 6
    assert rig.clock.now_ms() - started == (2 + 4 + 8 + 16 + 30) * 1000
    notes = rig.meta.notifications(task_id)
    assert len(notes) == 7
    assert notes[-1].text == "gave up after 6 failures; last error RuntimeError"
    assert all("transient detail" not in n.text for n in notes)
    rig.runner.drain()
    assert len(calls) == 6


def test_repeating_a_failure_record_does_not_add_rows(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([])
    task_id = rig.lk.submit("dana", "hello")
    for _ in range(5):
        rig.lk.record_runner_error(task_id, "RuntimeError", "1")
    assert len(rig.meta.notifications(task_id)) == 1


def test_two_failure_streaks_both_keep_their_notices(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([reply(text="a")])
    real = rig.lk.run
    plan = ["fail", "ok"]  # streak 1: one failure, then success

    def run(task: str) -> Any:
        if plan.pop(0) == "fail":
            raise RuntimeError("detail")
        return real(task)

    def errors() -> list[str]:
        return [n.effect_id for n in rig.meta.notifications(task_id) if n.kind == "runner_error"]

    rig.lk.run = run  # type: ignore[assignment]
    task_id = rig.lk.submit("dana", "one")
    rig.runner.drain()
    assert rig.lk.state(task_id).status is TaskStatus.DONE
    assert len(errors()) == 1

    # Streak 2 on the same task: six failures, then it gives up.
    plan[:] = ["fail"] * 6
    rig.clock.advance_to(rig.clock.now_ms() + 1000)
    rig.runner.enqueue(task_id)
    rig.runner.drain()
    assert plan == []
    ids = errors()
    assert len(ids) == 1 + 6 + 1
    assert len(set(ids)) == len(ids)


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


def test_a_tampered_task_is_neither_recovered_nor_woken(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    approve(rig, task_id)
    state = rig.lk.state(task_id)
    decoy = ApprovalDecided(
        "squat-1", rig.clock.now_ms(), "decoy", "decoy", Decision.APPROVE, "decoy", "dana", 0
    )
    rig.store.append_external(task_id, decoy, expected_version=state.version)
    assert rig.lk.tampered(task_id)
    fresh = Runner(rig.lk, rig.store, rig.clock)
    assert fresh.recover() == 0
    assert rig.runner._wake_at(task_id, rig.lk.state(task_id)) is None
    rig.runner.drain()
    assert [w for w in mock.writes if w.actor == "lockkeeper"] == []


APR = "apr_" + "0" * 24


@pytest.mark.parametrize(
    ("event_id", "approval_id", "decision"),
    [
        ("odd-1", 123, Decision.APPROVE),  # an approval id that is not text
        (f"{APR}:approve", APR, "approve"),  # a decision that is not a Decision
    ],
)
def test_an_external_event_with_a_malformed_field_is_tampering_and_recovery_skips_it(
    make_rig: Callable[..., Rig], event_id: str, approval_id: Any, decision: Any
) -> None:
    rig = make_rig(create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    state = rig.lk.state(task_id)
    # A store hands back whatever types were written; the event codec does not check them.
    odd = ApprovalDecided(
        event_id, rig.clock.now_ms(), "decoy", "decoy", decision, approval_id, "dana", 0
    )
    rig.store.inject(task_id, odd, expected_version=state.version)
    assert rig.lk.tampered(task_id)
    assert Runner(rig.lk, rig.store, rig.clock).recover() == 0


def _lost_create_rig(
    make_client: Callable[[MockJira], JiraClient], cfg: LockkeeperConfig, lag_ms: int = 4_000
) -> tuple[Rig, MockJira, str]:
    from conftest import BASE_FIXTURE
    from lockkeeper.mockjira.fixtures import load_fixture

    clock = Clock()
    mock = MockJira(clock, index_lag_ms=lag_ms)
    mock.load(load_fixture(BASE_FIXTURE))
    rig = Rig(mock, make_client, cfg, clock, create_plan())
    task_id = rig.lk.submit("dana", "make a task")
    rig.runner.drain()
    mock.faults.add(Fault("commit_then_timeout", "POST", r"/rest/api/3/issue"))
    return rig, mock, task_id


def test_an_issue_that_turns_confidential_inside_the_window_is_not_created_twice(
    make_client: Callable[[MockJira], JiraClient], cfg: LockkeeperConfig
) -> None:
    rig, mock, task_id = _lost_create_rig(make_client, cfg)
    before = set(mock.issues)
    approve(rig, task_id)
    with pytest.raises(RuntimeError):
        rig.runner.drain(max_rounds=1)  # the create commits, its answer is lost
    (fresh,) = [k for k in mock.issues if k not in before]
    mock.issues[fresh].labels = [*mock.issues[fresh].labels, "confidential"]
    rig.runner.drain()
    assert [k for k in mock.issues if k not in before] == [fresh]
    assert len([w for w in mock.writes if w.actor == "lockkeeper" and w.applied]) == 1


def test_known_limit_index_lag_beyond_the_reconcile_window_makes_a_duplicate_create(
    make_client: Callable[[MockJira], JiraClient], cfg: LockkeeperConfig
) -> None:
    """Documents a residual risk: the window (2 * index_lag_ms = 10 s) must exceed real lag."""
    rig, mock, task_id = _lost_create_rig(make_client, cfg, lag_ms=60_000)
    before = len(mock.issues)
    approve(rig, task_id)
    rig.runner.drain()
    assert len(mock.issues) == before + 2
