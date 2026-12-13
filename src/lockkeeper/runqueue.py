"""A durable queue of tasks that need a run, which any worker process can take tasks from.

The queue only decides who tries: sluice's fenced lease stays the real mutual exclusion. A row
exists for every task ever marked. `gen` counts marks and never restarts, so a worker can tell
whether the task was marked again while it ran, even if its claim expired. A row with no due time
is parked: the task is owed nothing until it is marked again.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol

import psycopg
from sluice.store.base import EventStore

_DDL = """
CREATE TABLE IF NOT EXISTS lockkeeper_runnable (
  task_id text PRIMARY KEY, due_at_ms bigint, gen bigint NOT NULL,
  failures int NOT NULL DEFAULT 0);
ALTER TABLE lockkeeper_runnable ALTER COLUMN due_at_ms DROP NOT NULL;
CREATE INDEX IF NOT EXISTS lockkeeper_runnable_due ON lockkeeper_runnable (due_at_ms);
CREATE TABLE IF NOT EXISTS lockkeeper_seen (
  task_id text PRIMARY KEY, version bigint NOT NULL);
"""


@dataclass(frozen=True)
class Claim:
    """One task a worker took from the queue, with the row's state at that moment."""

    task_id: str
    gen: int
    failures: int


class RunQueue(Protocol):
    """Which tasks are owed a run, and when."""

    def mark(self, task_id: str, now_ms: int) -> None:
        """Make the task due now and bump its generation. Failures are kept."""
        ...

    def claim(self, now_ms: int, hold_ms: int, limit: int) -> list[Claim]:
        """Take up to `limit` due tasks, earliest first, and hold each for `hold_ms`."""
        ...

    def finish(self, claim: Claim, *, wake_at_ms: int | None, version: int, now_ms: int) -> None:
        """Record the version the run ended at, then settle the row.

        Unmarked since the claim: park the row, or schedule it at `wake_at_ms`. Marked
        meanwhile, or ending at a version below one an earlier finish recorded: due now, since
        `wake_at_ms` was computed from stale state. Failures reset either way. The seen version
        never moves backwards.
        """
        ...

    def fail(self, claim: Claim, *, retry_at_ms: int, now_ms: int) -> None:
        """Count a failed run and retry at `retry_at_ms` (now if marked meanwhile).

        A parked row is left alone: a late failure must not revive it.
        """
        ...

    def lost_marks(self) -> list[str]:
        """Return tasks with no row whose log grew since their last finish, or never finished."""
        ...

    def due_at(self, task_id: str) -> int | None:
        """Return the task's due time, or None when it has no row or is parked."""
        ...

    def row(self, task_id: str) -> dict[str, int | None] | None:
        """Read the task's row as `{due_at_ms, gen, failures}`, or None when it has none."""
        ...


@dataclass
class _Row:
    due_at_ms: int | None
    gen: int
    failures: int = 0


class MemoryRunQueue:
    """Thread-safe in-memory RunQueue; `lost_marks` reads the store it was given."""

    def __init__(self, store: EventStore) -> None:
        """Remember the event store that `lost_marks` compares against."""
        self._store = store
        self._lock = threading.Lock()
        self._rows: dict[str, _Row] = {}
        self._seen: dict[str, int] = {}

    def mark(self, task_id: str, now_ms: int) -> None:
        """Make the task due now and bump its generation. Failures are kept."""
        with self._lock:
            row = self._rows.get(task_id)
            if row is None:
                self._rows[task_id] = _Row(now_ms, 1)
            else:
                row.due_at_ms = now_ms
                row.gen += 1

    def claim(self, now_ms: int, hold_ms: int, limit: int) -> list[Claim]:
        """Take up to `limit` due tasks, earliest first, and hold each for `hold_ms`."""
        with self._lock:
            due = sorted(
                (
                    item
                    for item in self._rows.items()
                    if item[1].due_at_ms is not None and item[1].due_at_ms <= now_ms
                ),
                key=lambda item: (item[1].due_at_ms or 0, item[0]),
            )[: max(limit, 0)]
            for _, row in due:
                row.due_at_ms = now_ms + hold_ms
            return [Claim(task_id, row.gen, row.failures) for task_id, row in due]

    def finish(self, claim: Claim, *, wake_at_ms: int | None, version: int, now_ms: int) -> None:
        """Record the version the run ended at, then settle the row."""
        with self._lock:
            seen = max(version, self._seen.get(claim.task_id, version))
            self._seen[claim.task_id] = seen
            row = self._rows.get(claim.task_id)
            if row is None:
                return
            if row.gen != claim.gen or seen > version:
                row.due_at_ms = now_ms
            else:
                row.due_at_ms = wake_at_ms
            row.failures = 0

    def fail(self, claim: Claim, *, retry_at_ms: int, now_ms: int) -> None:
        """Count a failed run and retry at `retry_at_ms` (now if marked meanwhile)."""
        with self._lock:
            row = self._rows.get(claim.task_id)
            if row is None or row.due_at_ms is None:
                return
            row.failures += 1
            row.due_at_ms = retry_at_ms if row.gen == claim.gen else now_ms

    def lost_marks(self) -> list[str]:
        """Return tasks with no row whose log grew since their last finish, or never finished."""
        with self._lock:
            rows = {task_id for task_id, row in self._rows.items() if row.due_at_ms is not None}
            seen = dict(self._seen)
        return [
            task_id
            for task_id in self._store.task_ids()
            if task_id not in rows and seen.get(task_id) != len(self._store.read(task_id))
        ]

    def due_at(self, task_id: str) -> int | None:
        """Return the task's due time, or None when it has no row or is parked."""
        with self._lock:
            row = self._rows.get(task_id)
            return None if row is None else row.due_at_ms

    def row(self, task_id: str) -> dict[str, int | None] | None:
        """Read the task's row as `{due_at_ms, gen, failures}`, or None when it has none."""
        with self._lock:
            found = self._rows.get(task_id)
            if found is None:
                return None
            return {"due_at_ms": found.due_at_ms, "gen": found.gen, "failures": found.failures}


def migrate_queue(dsn: str) -> None:
    """Create the run queue's tables if they do not exist. Safe to run repeatedly.

    Run sluice's own `migrate` first: `lost_marks` reads its event table.
    """
    with psycopg.connect(dsn) as conn:
        conn.execute(_DDL.encode())


class PostgresRunQueue:
    """RunQueue backed by Postgres; a connection is opened per operation."""

    def __init__(self, dsn: str) -> None:
        """Remember the connection string. Run `migrate_queue` first."""
        self._dsn = dsn

    def mark(self, task_id: str, now_ms: int) -> None:
        """Make the task due now and bump its generation. Failures are kept."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO lockkeeper_runnable (task_id, due_at_ms, gen) VALUES (%s, %s, 1) "
                "ON CONFLICT (task_id) DO UPDATE SET due_at_ms = EXCLUDED.due_at_ms, "
                "gen = lockkeeper_runnable.gen + 1",
                (task_id, now_ms),
            )

    def claim(self, now_ms: int, hold_ms: int, limit: int) -> list[Claim]:
        """Take up to `limit` due tasks, earliest first, and hold each for `hold_ms`."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT task_id, gen, failures FROM lockkeeper_runnable WHERE due_at_ms <= %s "
                "ORDER BY due_at_ms, task_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (now_ms, max(limit, 0)),
            ).fetchall()
            if rows:
                conn.execute(
                    "UPDATE lockkeeper_runnable SET due_at_ms = %s WHERE task_id = ANY(%s)",
                    (now_ms + hold_ms, [r[0] for r in rows]),
                )
        return [Claim(task_id, gen, failures) for task_id, gen, failures in rows]

    def finish(self, claim: Claim, *, wake_at_ms: int | None, version: int, now_ms: int) -> None:
        """Record the version the run ended at, then settle the row."""
        # One transaction: the upsert locks the seen row, so concurrent finishes of one task
        # settle the runnable row in the order their versions were recorded.
        with psycopg.connect(self._dsn) as conn:
            seen = conn.execute(
                "INSERT INTO lockkeeper_seen (task_id, version) VALUES (%s, %s) "
                "ON CONFLICT (task_id) DO UPDATE SET "
                "version = GREATEST(lockkeeper_seen.version, EXCLUDED.version) "
                "RETURNING version",
                (claim.task_id, version),
            ).fetchone()
            stale = seen is not None and seen[0] > version
            conn.execute(
                "UPDATE lockkeeper_runnable SET failures = 0, "
                "due_at_ms = CASE WHEN gen = %s AND NOT %s THEN %s::bigint ELSE %s END "
                "WHERE task_id = %s",
                (claim.gen, stale, wake_at_ms, now_ms, claim.task_id),
            )

    def fail(self, claim: Claim, *, retry_at_ms: int, now_ms: int) -> None:
        """Count a failed run and retry at `retry_at_ms` (now if marked meanwhile)."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "UPDATE lockkeeper_runnable SET failures = failures + 1, "
                "due_at_ms = CASE WHEN gen = %s THEN %s ELSE %s END "
                "WHERE task_id = %s AND due_at_ms IS NOT NULL",
                (claim.gen, retry_at_ms, now_ms, claim.task_id),
            )

    def lost_marks(self) -> list[str]:
        """Return tasks with no row whose log grew since their last finish, or never finished."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT e.task_id FROM "
                "(SELECT task_id, count(*) AS n FROM sluice_events GROUP BY task_id) e "
                "LEFT JOIN lockkeeper_seen s ON s.task_id = e.task_id "
                "WHERE s.version IS DISTINCT FROM e.n "
                "AND NOT EXISTS (SELECT 1 FROM lockkeeper_runnable r "
                "WHERE r.task_id = e.task_id AND r.due_at_ms IS NOT NULL) "
                "ORDER BY e.task_id"
            ).fetchall()
        return [r[0] for r in rows]

    def due_at(self, task_id: str) -> int | None:
        """Return the task's due time, or None when it has no row or is parked."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT due_at_ms FROM lockkeeper_runnable WHERE task_id = %s", (task_id,)
            ).fetchone()
        return None if row is None else row[0]

    def row(self, task_id: str) -> dict[str, int | None] | None:
        """Read the task's row as `{due_at_ms, gen, failures}`, or None when it has none."""
        with psycopg.connect(self._dsn) as conn:
            found = conn.execute(
                "SELECT due_at_ms, gen, failures FROM lockkeeper_runnable WHERE task_id = %s",
                (task_id,),
            ).fetchone()
        if found is None:
            return None
        return {"due_at_ms": found[0], "gen": found[1], "failures": found[2]}
