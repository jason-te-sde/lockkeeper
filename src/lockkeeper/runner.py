"""A threaded runner: runs tasks the service announces, fires timers, recovers after a restart.

sluice's `Worker.run` returns as soon as only future timers remain, so something must run the
task again when a timer is due. The runner keeps one wake-up time per task: the earliest
outstanding `SetTimer`, or the moment a lease held by a live or dead process expires. A task
with no live lease that still has an outstanding effect other than a timer or an approval
request is owed a run now: sluice's `Worker.run` can stop with work left (a dispatch that
started too late, a lease that was too short, a lease lost) and relies on the host to run the
task again, so the runner schedules it `RERUN_DELAY_MS` later. A task that waits for a human
has only an approval request and timers outstanding and parks. A task is never run by two
threads at once; an `enqueue` that arrives while it runs makes it run again.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from typing import Protocol

from sluice.core.effects import RequestApproval, SetTimer
from sluice.core.model import TERMINAL
from sluice.core.state import TaskState
from sluice.store.base import EventStore
from sluice.worker.ports import Clock

from lockkeeper.service import Lockkeeper, NotFound

IDLE_WAIT_S = 1.0
MAX_FAILURES = 6
MAX_BACKOFF_S = 30
RERUN_DELAY_MS = 1000
"""How long after a run that stopped with work left the task runs again.

Not 0: a run that keeps stopping early (for example on `lease_too_short`) must not spin.
"""


class AdvanceableClock(Protocol):
    """A clock tests can move forward."""

    def now_ms(self) -> int:
        """Return the current time in epoch milliseconds."""
        ...

    def advance_to(self, ms: int) -> None:
        """Move the clock forward to `ms` (never backwards)."""
        ...


class Runner:
    """Runs tasks on worker threads."""

    def __init__(
        self, service: Lockkeeper, store: EventStore, clock: Clock, *, threads: int = 2
    ) -> None:
        """Create a stopped runner; call `start` to run threads."""
        if threads < 1:
            raise ValueError(f"threads must be at least 1, got {threads}")
        self._service = service
        self._store = store
        self._clock = clock
        self._count = threads
        self._cond = threading.Condition()
        self._ready: deque[str] = deque()
        self._queued: set[str] = set()
        self._running: set[str] = set()
        self._dirty: set[str] = set()
        self._timers: dict[str, int] = {}
        self._failures: dict[str, tuple[int, int]] = {}
        self._stopping = False
        self._threads: list[threading.Thread] = []

    # -- public ------------------------------------------------------------------------------

    def start(self) -> None:
        """Start the worker threads."""
        with self._cond:
            if self._threads:
                raise RuntimeError("the runner is already started")
            self._stopping = False
        for i in range(self._count):
            thread = threading.Thread(target=self._loop, name=f"lockkeeper-runner-{i}", daemon=True)
            self._threads.append(thread)
            thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        """Ask the threads to finish their current task and wait up to `timeout_s` for them."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        deadline = time.monotonic() + timeout_s
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._threads = [t for t in self._threads if t.is_alive()]

    def enqueue(self, task_id: str) -> None:
        """Run the task as soon as a thread is free."""
        with self._cond:
            self._enqueue_locked(task_id)
            self._cond.notify()

    def recover(self) -> int:
        """Enqueue every task that is not finished and return how many were enqueued."""
        found = 0
        for task_id in self._store.task_ids():
            try:
                if self._service.tampered(task_id):
                    continue
                state = self._service.state(task_id)
            except NotFound:
                continue
            except Exception as exc:
                self._service.note_unreadable(task_id, exc)
                continue
            if state.status not in TERMINAL:
                self.enqueue(task_id)
                found += 1
        return found

    def drain(self, max_rounds: int = 1000) -> None:
        """Run synchronously until no task is runnable, moving a fake clock to each timer.

        For tests: do not combine with `start`. The clock must have `advance_to`.

        Raises:
            RuntimeError: The clock cannot be advanced, or the rounds ran out.
        """
        for _ in range(max_rounds):
            with self._cond:
                self._promote_due_locked()
                task_id = self._take_locked()
                if task_id is None:
                    if not self._timers:
                        return
                    self._advance_to(min(self._timers.values()))
                    continue
            self._execute(task_id)
        raise RuntimeError(f"tasks were still runnable after {max_rounds} rounds")

    # -- internals ---------------------------------------------------------------------------

    def _advance_to(self, ms: int) -> None:
        advance = getattr(self._clock, "advance_to", None)
        if advance is None:
            raise RuntimeError("drain needs a clock with advance_to")
        advance(ms)

    def _enqueue_locked(self, task_id: str) -> None:
        self._timers.pop(task_id, None)
        if task_id in self._running:
            self._dirty.add(task_id)
        elif task_id not in self._queued:
            self._queued.add(task_id)
            self._ready.append(task_id)

    def _promote_due_locked(self) -> None:
        now = self._clock.now_ms()
        for task_id in [t for t, at in self._timers.items() if at <= now]:
            self._enqueue_locked(task_id)

    def _take_locked(self) -> str | None:
        if not self._ready:
            return None
        task_id = self._ready.popleft()
        self._queued.discard(task_id)
        self._running.add(task_id)
        return task_id

    def _loop(self) -> None:
        while True:
            with self._cond:
                task_id: str | None = None
                while not self._stopping:
                    self._promote_due_locked()
                    task_id = self._take_locked()
                    if task_id is not None:
                        break
                    self._cond.wait(self._wait_s())
                if task_id is None:
                    return
            self._execute(task_id)

    def _wait_s(self) -> float:
        if not self._timers:
            return IDLE_WAIT_S
        until_ms = min(self._timers.values()) - self._clock.now_ms()
        return min(IDLE_WAIT_S, max(0.001, until_ms / 1000))

    def _execute(self, task_id: str) -> None:
        wake: int | None = None
        try:
            state = self._service.run(task_id)
            wake = self._wake_at(task_id, state)
            self._failures.pop(task_id, None)
        except Exception as exc:
            wake = self._failed(task_id, type(exc).__name__)
        with self._cond:
            self._running.discard(task_id)
            if task_id in self._dirty:
                self._dirty.discard(task_id)
                self._enqueue_locked(task_id)
            elif wake is not None:
                self._timers[task_id] = wake
            self._cond.notify()

    def _failed(self, task_id: str, error: str) -> int | None:
        """Record a failed run; return when to retry, or None once the runner gives up.

        Only the exception's type name is kept: the text of an error may carry Jira-supplied
        data. Retries back off as min(2**n, 30) seconds after the n-th consecutive failure.
        Notices are keyed by the time the streak began plus the failure number, so streaks never
        collide with each other, even across a restart (the in-memory count starts over then).

        Giving up is not sticky: a later enqueue (a decision, a cancel, a restart) starts the
        task again with a fresh set of attempts.
        """
        now = self._clock.now_ms()
        began, n = self._failures.get(task_id, (now, 0))
        n += 1
        with contextlib.suppress(Exception):
            self._service.record_runner_error(task_id, error, f"{began}:{n}")
        if n >= MAX_FAILURES:
            self._failures.pop(task_id, None)
            with contextlib.suppress(Exception):
                self._service.record_runner_error(
                    task_id, f"gave up after {n} failures; last error {error}", f"{began}:final"
                )
            return None
        self._failures[task_id] = (began, n)
        backoff_s: int = min(2**n, MAX_BACKOFF_S)
        return now + backoff_s * 1000

    def _wake_at(self, task_id: str, state: TaskState) -> int | None:
        return wake_at(self._service, self._store, self._clock, task_id, state)


def wake_at(
    service: Lockkeeper, store: EventStore, clock: Clock, task_id: str, state: TaskState
) -> int | None:
    """When the task needs to run again without anyone asking, or None.

    The earliest of: an outstanding timer, the expiry of a live lease, and (when no live lease
    exists and an effect other than a timer or an approval request is outstanding) now plus
    `RERUN_DELAY_MS`. Terminal and tampered tasks return None.
    """
    if state.status in TERMINAL or service.tampered(task_id):
        return None
    now = clock.now_ms()
    times = [e.fire_at for e in state.outstanding.values() if isinstance(e, SetTimer)]
    lease = store.lease(task_id)
    if lease is not None and lease.expires_at > now:
        times.append(lease.expires_at)
    elif any(not isinstance(e, SetTimer | RequestApproval) for e in state.outstanding.values()):
        times.append(now + RERUN_DELAY_MS)
    return min(times) if times else None
