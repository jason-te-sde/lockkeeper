"""Metadata lockkeeper keeps next to sluice's event log: who asked, open requests, feedback."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class TaskMeta:
    """Who submitted a task, with what words, and when."""

    task_id: str
    requester: str
    request: str
    created_at: int


@dataclass(frozen=True)
class Notification:
    """One message the runtime asked us to deliver."""

    effect_id: str
    task_id: str
    kind: str
    text: str
    at: int


@dataclass(frozen=True)
class Feedback:
    """A requester's rating of a finished task."""

    task_id: str
    user: str
    score: int
    correction: str
    at: int


class MetaStore(Protocol):
    """Storage for lockkeeper's own records."""

    def add_task(self, meta: TaskMeta) -> None:
        """Record a new task."""
        ...

    def task(self, task_id: str) -> TaskMeta | None:
        """Return the task's record, or None."""
        ...

    def tasks(self, limit: int = 50) -> list[TaskMeta]:
        """Return the newest tasks first."""
        ...

    def open_request(self, task_id: str, effect_id: str, plan_hash: str, at: int) -> None:
        """Record a pending approval request. Idempotent by effect id."""
        ...

    def close_request(self, effect_id: str, at: int) -> None:
        """Close one request, named by its effect id. Idempotent; unknown ids are ignored."""
        ...

    def pending_requests(self) -> list[tuple[str, str]]:
        """Return (task_id, plan_hash) for every open request, oldest first."""
        ...

    def add_notification(self, effect_id: str, task_id: str, kind: str, text: str, at: int) -> None:
        """Record a notification. Idempotent by effect id."""
        ...

    def notifications(self, task_id: str) -> list[Notification]:
        """Return the task's notifications, oldest first."""
        ...

    def set_feedback(self, task_id: str, user: str, score: int, correction: str, at: int) -> None:
        """Store the task's feedback, replacing any earlier one."""
        ...

    def feedback(self, task_id: str) -> Feedback | None:
        """Return the task's feedback, or None."""
        ...


@dataclass
class _Request:
    task_id: str
    plan_hash: str
    opened_at: int
    closed_at: int | None = None


class MemoryMeta:
    """Thread-safe in-memory MetaStore."""

    def __init__(self) -> None:
        """Create an empty store."""
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskMeta] = {}
        self._requests: dict[str, _Request] = {}
        self._notes: dict[str, Notification] = {}
        self._feedback: dict[str, Feedback] = {}

    def add_task(self, meta: TaskMeta) -> None:
        """Record a new task."""
        with self._lock:
            self._tasks[meta.task_id] = meta

    def task(self, task_id: str) -> TaskMeta | None:
        """Return the task's record, or None."""
        with self._lock:
            return self._tasks.get(task_id)

    def tasks(self, limit: int = 50) -> list[TaskMeta]:
        """Return the newest tasks first."""
        with self._lock:
            ordered = sorted(self._tasks.values(), key=lambda m: m.created_at, reverse=True)
            return ordered[:limit]

    def open_request(self, task_id: str, effect_id: str, plan_hash: str, at: int) -> None:
        """Record a pending approval request. Idempotent by effect id."""
        with self._lock:
            self._requests.setdefault(effect_id, _Request(task_id, plan_hash, at))

    def close_request(self, effect_id: str, at: int) -> None:
        """Close one request, named by its effect id. Idempotent; unknown ids are ignored."""
        with self._lock:
            request = self._requests.get(effect_id)
            if request is not None and request.closed_at is None:
                request.closed_at = at

    def pending_requests(self) -> list[tuple[str, str]]:
        """Return (task_id, plan_hash) for every open request, oldest first."""
        with self._lock:
            open_ = [r for r in self._requests.values() if r.closed_at is None]
            return [(r.task_id, r.plan_hash) for r in sorted(open_, key=lambda r: r.opened_at)]

    def add_notification(self, effect_id: str, task_id: str, kind: str, text: str, at: int) -> None:
        """Record a notification. Idempotent by effect id."""
        with self._lock:
            self._notes.setdefault(effect_id, Notification(effect_id, task_id, kind, text, at))

    def notifications(self, task_id: str) -> list[Notification]:
        """Return the task's notifications, oldest first."""
        with self._lock:
            return sorted(
                (n for n in self._notes.values() if n.task_id == task_id), key=lambda n: n.at
            )

    def set_feedback(self, task_id: str, user: str, score: int, correction: str, at: int) -> None:
        """Store the task's feedback, replacing any earlier one."""
        with self._lock:
            self._feedback[task_id] = Feedback(task_id, user, score, correction, at)

    def feedback(self, task_id: str) -> Feedback | None:
        """Return the task's feedback, or None."""
        with self._lock:
            return self._feedback.get(task_id)
