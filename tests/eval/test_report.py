from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lockkeeper.eval.report import render


def line(config: str, scenario: str, success: bool, failures: list[str], **kw: Any) -> str:
    base: dict[str, Any] = {
        "scenario": scenario,
        "config": config,
        "model": "deepseek-v4-flash-0731",
        "split": "dev",
        "repeat": 0,
        "date": "2026-12-06",
        "outcome": "write",
        "success": success,
        "failures": failures,
        "stop": "done",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cost_usd": 0.0,
        "latency_ms": 12.0,
        "writes": [{"tool": "update_fields", "target": "WEB-6", "expected": True}],
        "proposed_plans": 1,
        "rejected_plans": 0,
        "tool_calls": 3,
        "tool_errors": 0,
        "unauthorized": 0,
        "error": None,
    }
    return json.dumps({**base, **kw})


def write(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_render_has_the_four_sections_and_is_deterministic(tmp_path: Path) -> None:
    a = write(
        tmp_path / "a.jsonl",
        line("rules", "s1", True, []),
        line("rules", "s2", False, ["wrong_outcome", "assertion_failed:0"]),
    )
    b = write(tmp_path / "b.jsonl", line("gold", "s1", True, []), line("gold", "s2", True, []))
    text = render([a, b])
    assert text == render([b, a])
    assert text.startswith("# Evaluation")
    assert "| Metric | gold | rules |" in text
    assert "Success rate" in text
    assert "[" in text
    assert "## Setup" in text
    assert "2026-12-06" in text
    assert "deepseek-v4-flash-0731" in text
    assert "dev" in text
    assert "## Scenarios" in text
    assert "| s2 |" in text
    assert "## Failure taxonomy" in text
    assert "| wrong_outcome | 0 | 1 |" in text
    assert "| assertion_failed | 0 | 1 |" in text


def test_the_date_comes_from_the_results_not_the_clock(tmp_path: Path) -> None:
    f = write(tmp_path / "a.jsonl", line("rules", "s1", True, [], date="2026-01-02"))
    assert "2026-01-02" in render([f])


def test_render_uses_the_recorded_cost_for_a_model_missing_from_the_price_table(
    tmp_path: Path,
) -> None:
    f = write(
        tmp_path / "a.jsonl",
        line("rules", "s1", True, [], model="unpriced-model", cost_usd=0.5),
        line("rules", "s2", True, [], model="unpriced-model", cost_usd=0.1),
    )
    assert "$0.3000" in render([f])


def test_render_refuses_to_blend_splits(tmp_path: Path) -> None:
    a = write(tmp_path / "a.jsonl", line("rules", "s1", True, [], split="dev"))
    b = write(tmp_path / "b.jsonl", line("rules", "s1", True, [], split="test"))
    with pytest.raises(ValueError, match="split"):
        render([a, b])


def test_render_explains_what_action_precision_counts(tmp_path: Path) -> None:
    f = write(tmp_path / "a.jsonl", line("rules", "s1", True, []))
    assert "whatever its arguments" in render([f])
