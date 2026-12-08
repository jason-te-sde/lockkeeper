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


def test_success_is_also_reported_without_the_model_error_runs(tmp_path: Path) -> None:
    f = write(
        tmp_path / "a.jsonl",
        line("rules", "s1", True, []),
        line("rules", "s2", False, ["model_error"], stop="model_error", error="ModelError"),
        line("rules", "s3", False, ["wrong_outcome"]),
    )
    text = render([f])
    assert "| Success rate | 33.3% [" in text
    assert "| Success rate excluding model errors | 50.0% [" in text
    assert "| Model-error runs | 1 |" in text


def test_the_report_states_the_total_spend(tmp_path: Path) -> None:
    f = write(
        tmp_path / "a.jsonl",
        line("rules", "s1", True, [], cost_usd=0.25),
        line("single_agent", "s1", True, [], cost_usd=0.5),
    )
    assert "- Total spend: $0.7500" in render([f])


def test_a_paired_bootstrap_compares_rules_with_single_agent(tmp_path: Path) -> None:
    rules = write(
        tmp_path / "r.jsonl",
        *(line("rules", f"s{i}", i < 8, [] if i < 8 else ["wrong_outcome"]) for i in range(10)),
    )
    single = write(
        tmp_path / "s.jsonl",
        *(
            line("single_agent", f"s{i}", i < 5, [] if i < 5 else ["wrong_outcome"])
            for i in range(10)
        ),
    )
    text = render([rules, single])
    assert "rules minus single_agent" in text.lower()
    assert "+30.0 points" in text
    assert "paired bootstrap over 10 scenarios" in text
    assert render([single, rules]) == text


def test_the_paired_bootstrap_is_left_out_without_both_configs(tmp_path: Path) -> None:
    f = write(tmp_path / "a.jsonl", line("rules", "s1", True, []))
    assert "paired bootstrap" not in render([f])


def test_two_files_for_the_same_config_are_not_merged(tmp_path: Path) -> None:
    a = write(tmp_path / "a.jsonl", line("rules", "s1", True, []))
    b = write(tmp_path / "b.jsonl", line("rules", "s2", True, []))
    with pytest.raises(ValueError, match="rules"):
        render([a, b])


def test_the_paired_bootstrap_pairs_only_within_one_model(tmp_path: Path) -> None:
    def rows(config: str, model: str, wins: int) -> Path:
        return write(
            tmp_path / f"{config}-{model}.jsonl",
            *(
                line(config, f"s{i}", i < wins, [] if i < wins else ["wrong_outcome"], model=model)
                for i in range(10)
            ),
        )

    text = render(
        [
            rows("rules", "model-a", 8),
            rows("single_agent", "model-a", 5),
            rows("rules", "model-b", 2),
        ]
    )
    assert text.count("Rules minus single_agent") == 1
    assert "(model-a)" in text
    assert "+30.0 points" in text


def test_report_pairs_planner_executor_with_single_agent(tmp_path: Path) -> None:
    planner = write(
        tmp_path / "p.jsonl",
        *(
            line("planner_executor", f"s{i}", i < 8, [] if i < 8 else ["wrong_outcome"])
            for i in range(10)
        ),
    )
    single = write(
        tmp_path / "s.jsonl",
        *(
            line("single_agent", f"s{i}", i < 5, [] if i < 5 else ["wrong_outcome"])
            for i in range(10)
        ),
    )
    text = render([planner, single])
    assert "planner_executor minus single_agent success rate (" in text
    assert "+30.0 points" in text
    assert "paired bootstrap over 10 scenarios" in text
    assert "Rules minus single_agent" not in text
