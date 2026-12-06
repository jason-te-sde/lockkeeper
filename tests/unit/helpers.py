from __future__ import annotations

from typing import Any

from sluice.core.model import Action, ToolCall
from sluice.tools import ToolRegistry

from lockkeeper.mockjira.core import MockJira

IDEM = "abcdef0123456789-key"
LABEL = "lk-abcdef012345"
MARKER = "[lockkeeper:lk-abcdef012345]"


def prepare(registry: ToolRegistry, tool: str, **args: Any) -> Action:
    (action,) = registry.prepare([ToolCall("c1", tool, args)])
    return action


def confidential_key(mock: MockJira) -> str:
    return next(
        k for k, i in mock.issues.items() if i.project == "WEB" and "confidential" in i.labels
    )


def todo_key(mock: MockJira) -> str:
    """A readable WEB issue in To Do."""
    return next(
        k
        for k, i in mock.issues.items()
        if i.project == "WEB" and i.status == "To Do" and "confidential" not in i.labels
    )


def ours(mock: MockJira) -> list[Any]:
    return [w for w in mock.writes if w.actor == "lockkeeper"]
