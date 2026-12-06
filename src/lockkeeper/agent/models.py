"""The model factory."""

from __future__ import annotations

import os
from collections.abc import Sequence

from sluice.core.model import Message, ToolCall, ToolSpec
from sluice.models.base import ModelAdapter, ModelReply
from sluice.models.openai_compat import OpenAICompatAdapter
from sluice.models.scripted import ScriptedModel

from lockkeeper.config import ConfigError, LockkeeperConfig

KEY_VARIABLE = "DO_MODEL_ACCESS_KEY"


def build_model(
    cfg: LockkeeperConfig, *, scripted: Sequence[ModelReply] | None = None
) -> ModelAdapter:
    """Return the model adapter: a scripted one when replies are given, else the hosted one.

    Raises:
        ConfigError: The hosted model is wanted and `DO_MODEL_ACCESS_KEY` is not set.
    """
    if scripted is not None:
        return ScriptedModel(list(scripted))
    key = os.environ.get(KEY_VARIABLE)
    if not key:
        raise ConfigError(f"{KEY_VARIABLE} is not set; it holds the model access key")
    return OpenAICompatAdapter(cfg.model_base_url, key, provider="digitalocean")


class DemoModel:
    """A canned model for demos and the end-to-end run: it raises WEB-3 to Highest.

    The script is picked from the number of assistant turns so far, so it works for any number
    of requests: read the issue, propose the priority change, then report it.
    """

    provider = "demo"

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Return the next canned turn for this conversation."""
        del model, system, tools
        turns = sum(1 for m in messages if m.role == "assistant")
        if turns == 0:
            return ModelReply("", (ToolCall("demo-1", "get_issue", {"key": "WEB-3"}),), 10, 5)
        if turns == 1:
            call = ToolCall("demo-2", "update_fields", {"key": "WEB-3", "priority": "Highest"})
            return ModelReply("", (call,), 10, 5)
        return ModelReply("Raised WEB-3 to Highest.", (), 10, 5)
