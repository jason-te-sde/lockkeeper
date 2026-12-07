from __future__ import annotations

import threading

import psycopg
import pytest

from lockkeeper.meta import MetaStore, PostgresMeta, TaskMeta, migrate_meta
from meta_contract import MetaContract

pytestmark = pytest.mark.integration


@pytest.fixture
def meta(dsn: str) -> MetaStore:
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE lk_tasks, lk_requests, lk_notifications, lk_feedback")
    return PostgresMeta(dsn)


class TestPostgresMeta(MetaContract):
    pass


def test_migrate_meta_is_repeatable(dsn: str) -> None:
    migrate_meta(dsn)
    migrate_meta(dsn)


def test_concurrent_duplicate_writes_leave_one_row(dsn: str, meta: MetaStore) -> None:
    meta.add_task(TaskMeta("t1", "dana", "req", 1))
    errors: list[BaseException] = []

    def work() -> None:
        try:
            meta.open_request("t1", "e1", "h1", 5)
            meta.add_notification("n1", "t1", "finish", "done", 6)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert meta.pending_requests() == [("t1", "h1")]
    assert len(meta.notifications("t1")) == 1
