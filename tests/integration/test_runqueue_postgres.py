from __future__ import annotations

import threading
import time

import psycopg
import pytest
from sluice.store.base import EventStore
from sluice.store.postgres import PostgresStore

from lockkeeper.runqueue import PostgresRunQueue, RunQueue, migrate_queue
from runqueue_contract import RunQueueContract

pytestmark = pytest.mark.integration


@pytest.fixture
def store(dsn: str) -> EventStore:
    migrate_queue(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE lockkeeper_runnable, lockkeeper_seen")
        conn.execute("TRUNCATE sluice_tasks CASCADE")
    return PostgresStore(dsn)


@pytest.fixture
def queue(dsn: str, store: EventStore) -> RunQueue:
    return PostgresRunQueue(dsn)


class TestPostgresRunQueue(RunQueueContract):
    pass


def test_migrate_queue_is_repeatable(dsn: str) -> None:
    migrate_queue(dsn)
    migrate_queue(dsn)


def test_two_claimers_never_hold_the_same_task(dsn: str, store: EventStore) -> None:
    queue = PostgresRunQueue(dsn)
    ids = [f"t{i}" for i in range(20)]
    for task_id in ids:
        queue.mark(task_id, 1000)
    claimed: list[list[str]] = [[], []]
    errors: list[BaseException] = []
    deadline = time.monotonic() + 2

    def work(slot: int) -> None:
        try:
            while time.monotonic() < deadline:
                claimed[slot].extend(c.task_id for c in queue.claim(2000, 60_000, 3))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert sorted(claimed[0] + claimed[1]) == sorted(ids)
