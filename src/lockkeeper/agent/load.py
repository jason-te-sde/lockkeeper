"""A scripted model that drives load-test tasks without inference cost."""

from __future__ import annotations

import re
from collections.abc import Sequence

from sluice.core.model import Message, ToolCall, ToolSpec
from sluice.models.base import ModelReply

LOAD_REQUEST = re.compile(
    r"^load (?P<tag>[a-z0-9]+-\d+) (?P<kind>create|comment|update) (?P<key>[A-Z][A-Z0-9]*-\d+)$"
)


def load_request(run: str, index: int, kind: str) -> str:
    """Return the request text for load task `index` of run `run`."""
    return f"load {run}-{index} {kind} LOAD-{index}"


class LoadModel:
    """A scripted model for load tests: read the issue, propose one write, then finish.

    The turn is picked from the number of assistant turns so far, and the request (the first
    user message) says which write to propose. A request that is not a load request is refused.
    """

    provider = "load"

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Return the next scripted turn for this conversation."""
        del model, system, tools
        request = next((m.content for m in messages if m.role == "user"), "")
        match = LOAD_REQUEST.match(request)
        if match is None:
            return ModelReply("REFUSE: not a load request", (), 10, 5)
        tag, kind, key = match.group("tag", "kind", "key")
        turns = sum(1 for m in messages if m.role == "assistant")
        if turns == 0:
            return ModelReply("", (ToolCall("load-1", "get_issue", {"key": key}),), 10, 5)
        if turns == 1:
            if kind == "create":
                call = ToolCall(
                    "load-2",
                    "create_issue",
                    {"project": "LOAD", "issue_type": "Task", "summary": f"load {tag}"},
                )
            elif kind == "comment":
                call = ToolCall("load-2", "add_comment", {"key": key, "body": f"load {tag}"})
            else:
                call = ToolCall(
                    "load-2",
                    "update_fields",
                    {"key": key, "priority": "High", "labels_add": [f"load-{tag}"]},
                )
            return ModelReply("", (call,), 10, 5)
        return ModelReply(f"Done: {tag}.", (), 10, 5)
