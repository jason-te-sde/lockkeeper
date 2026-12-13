"""The behaviour every RunQueue must have; each implementation subclasses this."""

from __future__ import annotations

from sluice.core.config import KernelConfig
from sluice.core.events import Cancelled, Submitted
from sluice.core.step import fold
from sluice.store.base import EventStore

from lockkeeper.runqueue import Claim, RunQueue

KERNEL = KernelConfig(binding_key=b"k" * 32, execute_timeout_ms=20_000)


def create(store: EventStore, task_id: str = "t1") -> str:
    """Create a task with only its submission in the log."""
    store.create_task(Submitted(f"{task_id}:submitted", 1, task_id, "req", "m", ()))
    return task_id


class RunQueueContract:
    """Contract tests; a subclass provides the `queue` and `store` fixtures."""

    def test_mark_then_claim_returns_the_task_once(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        assert queue.claim(1000, 5000, 10) == [Claim("t", 1, 0)]
        assert queue.claim(1001, 5000, 10) == []
        assert queue.claim(6000, 5000, 10) == [Claim("t", 1, 0)]

    def test_row_reads_the_state_of_a_task_without_changing_it(self, queue: RunQueue) -> None:
        assert queue.row("t") is None
        queue.mark("t", 1000)
        assert queue.row("t") == {"due_at_ms": 1000, "gen": 1, "failures": 0}
        (c,) = queue.claim(1000, 5000, 10)
        queue.fail(c, retry_at_ms=4000, now_ms=1000)
        assert queue.row("t") == {"due_at_ms": 4000, "gen": 1, "failures": 1}
        (c,) = queue.claim(4000, 5000, 10)
        queue.finish(c, wake_at_ms=None, version=1, now_ms=4000)
        assert queue.row("t") == {"due_at_ms": None, "gen": 1, "failures": 0}

    def test_finish_without_a_wake_parks_the_row(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 5000, 10)
        queue.finish(c, wake_at_ms=None, version=1, now_ms=1000)
        assert queue.due_at("t") is None
        assert queue.claim(10**9, 5000, 10) == []
        queue.mark("t", 2000)
        assert queue.claim(2000, 5000, 10) == [Claim("t", 2, 0)]

    def test_finish_with_a_wake_sets_the_due_time(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 5000, 10)
        queue.finish(c, wake_at_ms=9000, version=1, now_ms=1000)
        assert queue.due_at("t") == 9000
        assert queue.claim(8999, 5000, 10) == []
        assert queue.claim(9000, 5000, 10) == [Claim("t", 1, 0)]

    def test_a_mark_during_a_run_makes_finish_rerun_now(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 5000, 10)
        queue.mark("t", 1500)
        queue.finish(c, wake_at_ms=None, version=1, now_ms=2000)
        assert queue.claim(2000, 5000, 10) == [Claim("t", 2, 0)]

    def test_fail_counts_failures_and_keeps_the_row(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 5000, 10)
        queue.fail(c, retry_at_ms=4000, now_ms=1000)
        assert queue.claim(3999, 5000, 10) == []
        assert queue.claim(4000, 5000, 10) == [Claim("t", 1, 1)]
        for _ in range(5):
            queue.fail(Claim("t", 1, 0), retry_at_ms=5000, now_ms=4000)
        assert queue.due_at("t") == 5000

    def test_fail_after_a_mark_during_the_run_retries_now(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 5000, 10)
        queue.mark("t", 1500)
        queue.fail(c, retry_at_ms=9000, now_ms=2000)
        assert queue.claim(2000, 5000, 10) == [Claim("t", 2, 1)]

    def test_claim_honours_limit_and_due_order(self, queue: RunQueue) -> None:
        queue.mark("a", 3000)
        queue.mark("b", 1000)
        queue.mark("c", 2000)
        assert queue.claim(5000, 100, 2) == [Claim("b", 1, 0), Claim("c", 1, 0)]

    def test_version_equals_the_number_of_stored_events(
        self, queue: RunQueue, store: EventStore
    ) -> None:
        task_id = create(store)
        events = [se.event for se in store.read(task_id)]
        assert fold(task_id, events, KERNEL).version == len(store.read(task_id)) == 1
        store.append_external(task_id, Cancelled("t1:c", 2, "stop"), expected_version=1)
        events = [se.event for se in store.read(task_id)]
        assert fold(task_id, events, KERNEL).version == len(store.read(task_id)) == 2

    def test_lost_marks_finds_a_task_whose_log_grew_after_its_last_finish(
        self, queue: RunQueue, store: EventStore
    ) -> None:
        task_id = create(store)
        assert queue.lost_marks() == [task_id]
        queue.mark(task_id, 1000)
        assert queue.lost_marks() == []
        (c,) = queue.claim(1000, 5000, 10)
        assert queue.lost_marks() == []
        queue.finish(c, wake_at_ms=None, version=1, now_ms=1000)
        assert queue.lost_marks() == []
        store.append_external(task_id, Cancelled("t1:c", 2, "stop"), expected_version=1)
        assert queue.lost_marks() == [task_id]
        queue.mark(task_id, 3000)
        assert queue.lost_marks() == []

    def test_a_late_finish_from_an_expired_claim_never_drops_a_fresh_mark(
        self, queue: RunQueue
    ) -> None:
        queue.mark("t", 1000)
        (a,) = queue.claim(1000, 100, 10)
        (b,) = queue.claim(1200, 100, 10)
        assert a.gen == b.gen == 1
        queue.finish(b, wake_at_ms=None, version=1, now_ms=1250)
        queue.mark("t", 1300)
        queue.finish(a, wake_at_ms=None, version=1, now_ms=1400)
        assert queue.claim(1400, 5000, 10) == [Claim("t", 2, 0)]

    def test_a_finish_that_saw_a_shorter_log_than_an_earlier_finish_reruns_now(
        self, queue: RunQueue
    ) -> None:
        # Two claims at one generation: the run that read less of the log computed its wake
        # time from stale state, so it must not park the task when it finishes last.
        queue.mark("t", 1000)
        (a,) = queue.claim(1000, 100, 10)
        (b,) = queue.claim(1200, 100, 10)
        assert a.gen == b.gen
        queue.finish(b, wake_at_ms=2000, version=5, now_ms=1300)
        queue.finish(a, wake_at_ms=None, version=3, now_ms=1400)
        assert queue.due_at("t") == 1400

    def test_a_late_fail_does_not_revive_a_parked_row(self, queue: RunQueue) -> None:
        queue.mark("t", 1000)
        (c,) = queue.claim(1000, 100, 10)
        queue.finish(c, wake_at_ms=None, version=1, now_ms=1100)
        queue.fail(c, retry_at_ms=1200, now_ms=1200)
        assert queue.claim(10**9, 5000, 10) == []

    def test_finish_never_moves_the_seen_version_backwards(
        self, queue: RunQueue, store: EventStore
    ) -> None:
        task_id = create(store)
        store.append_external(task_id, Cancelled("t1:c", 2, "stop"), expected_version=1)
        queue.mark(task_id, 1000)
        (c,) = queue.claim(1000, 100, 10)
        queue.finish(c, wake_at_ms=None, version=2, now_ms=1000)
        queue.mark(task_id, 1100)
        (late,) = queue.claim(1100, 100, 10)
        queue.finish(late, wake_at_ms=None, version=1, now_ms=1100)
        assert queue.lost_marks() == []

    def test_lost_marks_finds_a_parked_task_whose_log_grew(
        self, queue: RunQueue, store: EventStore
    ) -> None:
        task_id = create(store)
        queue.mark(task_id, 1000)
        (c,) = queue.claim(1000, 100, 10)
        queue.finish(c, wake_at_ms=None, version=1, now_ms=1000)
        assert queue.lost_marks() == []
        store.append_external(task_id, Cancelled("t1:c", 2, "stop"), expected_version=1)
        assert queue.lost_marks() == [task_id]
