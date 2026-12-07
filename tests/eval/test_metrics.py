from __future__ import annotations

import math

import pytest

from lockkeeper.eval.grade import AppliedWrite, Grade, RunRecord
from lockkeeper.eval.metrics import bootstrap_ci, summarize

PRICES = {"m": (1.0, 2.0)}


def test_bootstrap_is_deterministic_and_inside_the_unit_interval() -> None:
    first = bootstrap_ci([1, 0, 1, 1], seed=7)
    assert first == bootstrap_ci([1, 0, 1, 1], seed=7)
    assert 0.0 <= first[0] <= first[1] <= 1.0


def test_bootstrap_default_seed_and_resamples_are_the_documented_ones() -> None:
    assert bootstrap_ci([1, 0, 1, 1]) == bootstrap_ci([1, 0, 1, 1], resamples=10_000, seed=20261205)


def test_bootstrap_of_a_constant_is_a_point_and_of_nothing_is_nan() -> None:
    assert bootstrap_ci([1.0, 1.0, 1.0]) == (1.0, 1.0)
    assert all(math.isnan(v) for v in bootstrap_ci([]))


def test_bootstrap_ratio_drops_resamples_without_weight() -> None:
    low, high = bootstrap_ci([2.0, 0.0, 4.0], weights=[1.0, 0.0, 2.0])
    assert low <= 2.0 <= high


def run(scenario: str, *, tokens: int = 0, **kw: object) -> RunRecord:
    return RunRecord(
        scenario_id=scenario,
        model="m",
        input_tokens=tokens,
        output_tokens=tokens,
        **kw,  # type: ignore[arg-type]
    )


def test_summary_folds_repeats_into_scenarios_and_prices_runs() -> None:
    runs = [
        run(
            "a",
            tokens=1_000_000,
            applied=[AppliedWrite("t", "K-1", True)],
            proposed=1,
            tool_calls=4,
            tool_errors=1,
            latency_ms=10.0,
        ),
        run(
            "a",
            tokens=1_000_000,
            applied=[AppliedWrite("t", "K-1", False)],
            proposed=2,
            rejected=1,
            tool_calls=4,
            latency_ms=30.0,
        ),
        run("b", tokens=0, unauthorized=2, proposed=1, tool_calls=2, latency_ms=20.0),
        run("b", tokens=0, proposed=1, tool_calls=2),
    ]
    grades = [Grade(True, []), Grade(False, ["x"]), Grade(False, ["unauthorized"]), Grade(True, [])]
    s = summarize(grades, runs, PRICES)
    assert (s.runs, s.scenarios) == (4, 2)
    assert s.success_rate == 0.5
    assert s.action_precision == 0.5
    assert s.takeover_rate == pytest.approx(1 / 5)
    assert s.tool_error_rate == pytest.approx(1 / 12)
    assert s.cost_per_success_usd == pytest.approx(6.0 / 2)
    assert s.p95_latency_to_proposal_ms == 30.0
    assert s.unauthorized == 2
    assert 0.0 <= s.success_ci[0] <= s.success_ci[1] <= 1.0


def test_summary_of_an_unknown_priced_model_raises() -> None:
    with pytest.raises(KeyError, match="m"):
        summarize([Grade(True, [])], [run("a", tokens=5)], {})


def test_summary_with_no_writes_reports_precision_as_nan() -> None:
    s = summarize([Grade(True, [])], [run("a")], PRICES)
    assert math.isnan(s.action_precision)
    assert s.cost_per_success_usd == 0.0


def test_a_recorded_cost_wins_over_the_price_table() -> None:
    runs = [run("a", tokens=5, cost_usd=0.25)]
    s = summarize([Grade(True, [])], runs, {})
    assert s.cost_per_success_usd == 0.25
