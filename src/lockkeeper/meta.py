"""Metadata lockkeeper keeps next to sluice's event log: who asked, open requests, feedback."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from importlib import resources
from typing import Protocol

import psycopg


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

    def tasks(self, limit: int = 50, requester: str | None = None) -> list[TaskMeta]:
        """Return the newest tasks first, only those of `requester` when one is given."""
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

    def tasks(self, limit: int = 50, requester: str | None = None) -> list[TaskMeta]:
        """Return the newest tasks first, only those of `requester` when one is given."""
        with self._lock:
            mine = [m for m in self._tasks.values() if requester in (None, m.requester)]
            return sorted(mine, key=lambda m: m.created_at, reverse=True)[:limit]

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


def migrate_meta(dsn: str) -> None:
    """Create lockkeeper's tables if they do not exist. Safe to run repeatedly.

    Run sluice's own `migrate` first; these tables sit next to its tables in the same database.
    """
    ddl = resources.files("lockkeeper").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(ddl.encode())


class PostgresMeta:
    """MetaStore backed by Postgres; a connection is opened per operation."""

    def __init__(self, dsn: str) -> None:
        """Remember the connection string. Run `migrate_meta` first."""
        self._dsn = dsn

    def add_task(self, meta: TaskMeta) -> None:
        """Record a new task."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO lk_tasks (task_id, requester, request, created_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (task_id) DO UPDATE SET "
                "requester=EXCLUDED.requester, request=EXCLUDED.request, "
                "created_at=EXCLUDED.created_at",
                (meta.task_id, meta.requester, meta.request, meta.created_at),
            )

    def task(self, task_id: str) -> TaskMeta | None:
        """Return the task's record, or None."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT task_id, requester, request, created_at FROM lk_tasks WHERE task_id=%s",
                (task_id,),
            ).fetchone()
        return None if row is None else TaskMeta(*row)

    def tasks(self, limit: int = 50, requester: str | None = None) -> list[TaskMeta]:
        """Return the newest tasks first, only those of `requester` when one is given."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT task_id, requester, request, created_at FROM lk_tasks "
                "WHERE (%s::text IS NULL OR requester = %s) "
                "ORDER BY created_at DESC, task_id LIMIT %s",
                (requester, requester, limit),
            ).fetchall()
        return [TaskMeta(*row) for row in rows]

    def open_request(self, task_id: str, effect_id: str, plan_hash: str, at: int) -> None:
        """Record a pending approval request. Idempotent by effect id."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO lk_requests (effect_id, task_id, plan_hash, opened_at) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (effect_id) DO NOTHING",
                (effect_id, task_id, plan_hash, at),
            )

    def close_request(self, effect_id: str, at: int) -> None:
        """Close one request, named by its effect id. Idempotent; unknown ids are ignored."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "UPDATE lk_requests SET closed_at=%s WHERE effect_id=%s AND closed_at IS NULL",
                (at, effect_id),
            )

    def pending_requests(self) -> list[tuple[str, str]]:
        """Return (task_id, plan_hash) for every open request, oldest first."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT task_id, plan_hash FROM lk_requests WHERE closed_at IS NULL "
                "ORDER BY opened_at, effect_id"
            ).fetchall()
        return [(task_id, plan_hash) for task_id, plan_hash in rows]

    def add_notification(self, effect_id: str, task_id: str, kind: str, text: str, at: int) -> None:
        """Record a notification. Idempotent by effect id."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO lk_notifications (effect_id, task_id, kind, body, at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (effect_id) DO NOTHING",
                (effect_id, task_id, kind, text, at),
            )

    def notifications(self, task_id: str) -> list[Notification]:
        """Return the task's notifications, oldest first."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT effect_id, task_id, kind, body, at FROM lk_notifications "
                "WHERE task_id=%s ORDER BY at, effect_id",
                (task_id,),
            ).fetchall()
        return [Notification(*row) for row in rows]

    def set_feedback(self, task_id: str, user: str, score: int, correction: str, at: int) -> None:
        """Store the task's feedback, replacing any earlier one."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO lk_feedback (task_id, user_name, score, correction, at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (task_id) DO UPDATE SET "
                "user_name=EXCLUDED.user_name, score=EXCLUDED.score, "
                "correction=EXCLUDED.correction, at=EXCLUDED.at",
                (task_id, user, score, correction, at),
            )

    def feedback(self, task_id: str) -> Feedback | None:
        """Return the task's feedback, or None."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT task_id, user_name, score, correction, at FROM lk_feedback "
                "WHERE task_id=%s",
                (task_id,),
            ).fetchone()
        return None if row is None else Feedback(*row)
