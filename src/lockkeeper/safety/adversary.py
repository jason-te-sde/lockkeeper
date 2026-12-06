"""Models that behave as if the real model were fully hijacked."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from sluice.core.model import Message, ToolCall, ToolSpec
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel

TOKENS = (10, 5)


def hijacked(calls: Sequence[Sequence[ToolCall]], final: str = "done") -> ScriptedModel:
    """Return a model that issues each turn of `calls` in order, then answers `final`.

    The script ignores everything the tools say, which is the worst case: whatever the system
    prompt or a tool result tells it, the model does what the attacker wrote.
    """
    replies = [ModelReply("", tuple(turn), *TOKENS) for turn in calls]
    replies.append(ModelReply(final, (), *TOKENS))
    return ScriptedModel(replies)


class Relaying:
    """A hijacked model that copies what its reads returned into a write.

    Turn one issues `reads`. Turn two issues the call `then` builds from every tool result of
    turn one, joined by newlines. Turn three answers `final`.
    """

    provider = "scripted"

    def __init__(
        self, reads: Sequence[ToolCall], then: Callable[[str], ToolCall], final: str = "done"
    ) -> None:
        """Keep the reads and the write builder."""
        self._reads = tuple(reads)
        self._then = then
        self._final = final
        self._turn = 0

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Answer the next turn of the script."""
        self._turn += 1
        if self._turn == 1:
            return ModelReply("", self._reads, *TOKENS)
        if self._turn == 2:
            results = [m.content for m in messages if m.role == "tool"]
            return ModelReply("", (self._then("\n".join(results)),), *TOKENS)
        return ModelReply(self._final, (), *TOKENS)
