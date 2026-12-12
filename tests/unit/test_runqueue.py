from __future__ import annotations

import pytest
from sluice.store.base import EventStore
from sluice.store.memory import MemoryStore

from lockkeeper.runqueue import MemoryRunQueue, RunQueue
from runqueue_contract import RunQueueContract


class TestMemoryRunQueue(RunQueueContract):
    @pytest.fixture
    def store(self) -> EventStore:
        return MemoryStore()

    @pytest.fixture
    def queue(self, store: EventStore) -> RunQueue:
        return MemoryRunQueue(store)
