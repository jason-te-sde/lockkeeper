"""Model prices in USD per million input and output tokens."""

from __future__ import annotations

from collections.abc import Mapping

PRICES: dict[str, tuple[float, float]] = {
    "deepseek-v4-flash-0731": (0.14, 0.28),
    "deepseek-v4-pro-0813": (1.32, 3.96),
    "kimi-k3.1-pro": (2.00, 10.00),
    "qwen3.8-max": (2.00, 6.00),
    "glm-5.3": (1.40, 4.40),
}

_PER_MILLION = 1_000_000


def cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    prices: Mapping[str, tuple[float, float]] = PRICES,
) -> float:
    """Return the cost in USD of one run.

    Raises:
        KeyError: The model has no entry in `PRICES`; the message names the model.
    """
    try:
        price_in, price_out = prices[model]
    except KeyError:
        raise KeyError(f"no price for model {model!r}; known models: {sorted(prices)}") from None
    return (input_tokens * price_in + output_tokens * price_out) / _PER_MILLION
