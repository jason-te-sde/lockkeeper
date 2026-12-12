"""A store stand-in for tests that write past the store's own check of external events."""

from __future__ import annotations

from sluice.core.events import Event
from sluice.store.base import EXTERNAL_EPOCH
from sluice.store.memory import MemoryStore


class DirectWriteStore(MemoryStore):
    """A MemoryStore that can also take an event the way a write straight into the database would.

    `append_external` keeps sluice's check, so a worker-only kind is refused there. `inject`
    skips that check, so a test can put such an event in the log and show that lockkeeper
    holds without the store's help.
    """

    def inject(self, task_id: str, event: Event, *, expected_version: int) -> int:
        """Append `event` at the external epoch with no check of its kind or fields."""
        stored = self._write(task_id, [event], expected_version, EXTERNAL_EPOCH, fenced=False)
        self._notify(task_id, stored)
        return expected_version + 1
