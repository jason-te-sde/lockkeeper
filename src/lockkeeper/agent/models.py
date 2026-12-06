"""The model factory."""

from __future__ import annotations

import os
from collections.abc import Sequence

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
