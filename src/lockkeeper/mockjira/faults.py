"""Fault injection for the mock Jira."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from lockkeeper.jira.model import JSON

FaultKind = Literal["commit_then_timeout", "error_500", "rate_limit_429", "concurrent_edit"]
EDIT_KEYS = frozenset({"priority", "labels_add", "status", "summary", "assignee"})


@dataclass(frozen=True)
class Fault:
    """One planned failure, matched on method and a full-match regex over the request path.

    `commit_then_timeout` applies the write and then fails to answer. `error_500` and
    `rate_limit_429` answer without applying anything. `concurrent_edit` makes "another user"
    change the issue named in the path just before the request is handled. `edit` holds that
    change (`{"priority": "High"}`, `{"labels_add": ["confidential"]}`, `{"status": "In Progress"}`,
    also `summary` and `assignee`); the default bumps the priority one step.
    """

    kind: FaultKind
    method: str
    path_regex: str
    times: int = 1
    edit: Mapping[str, JSON] | None = None

    def __post_init__(self) -> None:
        """Reject an edit the mock cannot apply, and a regex that does not compile."""
        unknown = sorted(set(self.edit or {}) - EDIT_KEYS)
        if unknown:
            raise ValueError(f"unknown concurrent edit keys {unknown}: allowed {sorted(EDIT_KEYS)}")
        re.compile(self.path_regex)


@dataclass
class FaultPlan:
    """Faults waiting to fire, in the order they were added."""

    _pending: list[list[object]] = field(default_factory=list)

    def add(self, fault: Fault) -> None:
        """Queue a fault to fire `fault.times` times."""
        self._pending.append([fault, fault.times])

    def take(self, method: str, path: str) -> Fault | None:
        """Return the first matching fault with shots left, using up one shot."""
        for entry in self._pending:
            fault, left = entry
            assert isinstance(fault, Fault)
            assert isinstance(left, int)
            if left <= 0 or fault.method.upper() != method.upper():
                continue
            if re.fullmatch(fault.path_regex, path):
                entry[1] = left - 1
                return fault
        return None
