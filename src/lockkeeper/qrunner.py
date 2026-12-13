"""A runner that takes its work from a RunQueue, so several processes can share one task set.

The queue only says who should try; sluice's fenced lease still keeps two workers from running
one task. A claim holds a row for `hold_ms`: if the worker dies, the row falls due again and
another worker takes the task over. After a run the row is scheduled at the task's next wake-up
(a timer, a lease expiry, or a short delay when the run stopped with work left and no live lease
holds the task) or parked. A failed run is retried with a back-off and never drops
the row.
"""

from __future__ import annotations

import contextlib
import threading
import time

from sluice.store.base import EventStore
from sluice.worker.ports import Clock

from lockkeeper.runner import wake_at
from lockkeeper.runqueue import Claim, RunQueue
from lockkeeper.service import LEASE_TTL_MS, Lockkeeper

MAX_BACKOFF_S = 30
SLOW_AFTER = 6
SLOW_RETRY_S = 300


class QueueRunner:
    """Claims due tasks from a RunQueue and runs them on worker threads."""

    def __init__(
        self,
        service: Lockkeeper,
        store: EventStore,
        queue: RunQueue,
        clock: Clock,
        *,
        threads: int = 4,
        poll_s: float = 0.1,
        sweep_s: float = 15.0,
        hold_ms: int = 2 * LEASE_TTL_MS,
    ) -> None:
        """Create a stopped runner; call `start` to run threads."""
        if threads < 1:
            raise ValueError(f"threads must be at least 1, got {threads}")
        self._service = service
        self._store = store
        self._queue = queue
        self._clock = clock
        self._count = threads
        self._poll_s = poll_s
        self._sweep_s = sweep_s
        self._hold_ms = hold_ms
        self._cond = threading.Condition()
        self._running = 0
        self._stop = threading.Event()
        self._deadline: float | None = None
        self._threads: list[threading.Thread] = []

    @property
    def running(self) -> int:
        """How many tasks are running now."""
        with self._cond:
            return self._running

    @property
    def stopping(self) -> bool:
        """Whether `stop` has been called."""
        return self._stop.is_set()

    # -- public ------------------------------------------------------------------------------

    def start(self) -> None:
        """Start the poller and the sweeper."""
        if self._threads:
            raise RuntimeError("the runner is already started")
        self._stop.clear()
        self._deadline = None
        for name, target in (("poll", self._poll_loop), ("sweep", self._sweep_loop)):
            thread = threading.Thread(target=target, name=f"lockkeeper-q{name}", daemon=True)
            self._threads.append(thread)
            thread.start()

    def stop(self, timeout_s: float = 25.0) -> None:
        """Stop claiming, then wait up to `timeout_s` for the running tasks to finish.

        A later call waits no longer than the first call's deadline: a worker drains once, and
        closing it afterwards must not start a second wait past its grace period.
        """
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
            deadline = time.monotonic() + timeout_s
            if self._deadline is not None:
                deadline = min(deadline, self._deadline)
            self._deadline = deadline
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._threads = [t for t in self._threads if t.is_alive()]
        with self._cond:
            while self._running > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)

    def run_once(self) -> int:
        """Claim the due tasks and run them in this thread; return how many ran."""
        claims = self._claim(self._count)
        for claim in claims:
            self._execute(claim)
        return len(claims)

    def sweep_once(self) -> int:
        """Mark every task whose log grew with no row to carry it; return how many."""
        lost = self._queue.lost_marks()
        now = self._clock.now_ms()
        for task_id in lost:
            self._queue.mark(task_id, now)
        return len(lost)

    # -- internals ---------------------------------------------------------------------------

    def _claim(self, limit: int) -> list[Claim]:
        """Claim up to `limit` tasks and count them as running before returning."""
        if limit < 1:
            return []
        with self._cond:
            claims = self._queue.claim(self._clock.now_ms(), self._hold_ms, limit)
            self._running += len(claims)
        return claims

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            claims: list[Claim] = []
            with contextlib.suppress(Exception):
                claims = self._claim(self._count - self.running)
            for claim in claims:
                threading.Thread(
                    target=self._execute, args=(claim,), name="lockkeeper-qrun", daemon=True
                ).start()
            if not claims:
                self._stop.wait(self._poll_s)

    def _sweep_loop(self) -> None:
        while not self._stop.wait(self._sweep_s):
            with contextlib.suppress(Exception):
                self.sweep_once()

    def _execute(self, claim: Claim) -> None:
        try:
            try:
                state = self._service.run(claim.task_id)
                wake = wake_at(self._service, self._store, self._clock, claim.task_id, state)
                self._queue.finish(
                    claim, wake_at_ms=wake, version=state.version, now_ms=self._clock.now_ms()
                )
            except Exception as exc:
                self._failed(claim, type(exc).__name__)
        finally:
            with self._cond:
                self._running -= 1
                self._cond.notify_all()

    def _failed(self, claim: Claim, error: str) -> None:
        """Record a failed run and schedule its retry.

        Only the exception's type name is kept: the text of an error may carry Jira-supplied
        data. The n-th consecutive failure retries after min(2**n, 30) seconds; from the sixth on
        the retry is slow but never stops. If this cannot be recorded the claim simply expires.
        """
        n = claim.failures + 1
        now = self._clock.now_ms()
        delay_s = min(2**n, MAX_BACKOFF_S) if n < SLOW_AFTER else SLOW_RETRY_S
        with contextlib.suppress(Exception):
            self._service.record_runner_error(claim.task_id, error, f"q{claim.gen}:{n}")
        with contextlib.suppress(Exception):
            self._queue.fail(claim, retry_at_ms=now + delay_s * 1000, now_ms=now)
