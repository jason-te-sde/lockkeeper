from __future__ import annotations

import pytest

from lockkeeper.meta import MemoryMeta, MetaStore
from meta_contract import MetaContract


class TestMemoryMeta(MetaContract):
    @pytest.fixture
    def meta(self) -> MetaStore:
        return MemoryMeta()
