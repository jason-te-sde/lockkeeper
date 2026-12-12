"""The test double that writes past sluice's check of external events."""

from __future__ import annotations

import pytest
from sluice.core.events import ActionOutcomeUnknown, Submitted
from sluice.store.base import EXTERNAL_EPOCH, ExternalEventRefused

from direct_store import DirectWriteStore


def _store() -> tuple[DirectWriteStore, str]:
    store = DirectWriteStore()
    submitted = Submitted("s1", 1, "t1", "do it", "m", ())
    store.create_task(submitted)
    return store, submitted.task_id


def test_a_worker_only_event_is_refused_by_append_external_and_stores_nothing() -> None:
    store, task_id = _store()
    event = ActionOutcomeUnknown("u1", 2, "k", "forged")
    with pytest.raises(ExternalEventRefused):
        store.append_external(task_id, event, expected_version=1)
    assert len(store.read(task_id)) == 1


def test_inject_stores_the_same_event_at_the_external_epoch() -> None:
    store, task_id = _store()
    event = ActionOutcomeUnknown("u1", 2, "k", "forged")
    assert store.inject(task_id, event, expected_version=1) == 2
    assert [(s.epoch, s.event) for s in store.read(task_id)][-1] == (EXTERNAL_EPOCH, event)
