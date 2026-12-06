"""Metrics over graded runs, with bootstrap confidence intervals over scenarios."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lockkeeper.eval.grade import Grade, RunRecord
from lockkeeper.eval.prices import cost

RESAMPLES = 10_000
SEED = 20261205
NAN = float("nan")

type Interval = tuple[float, float]


def bootstrap_ci(
    values: Sequence[float],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    weights: Sequence[float] | None = None,
) -> Interval:
    """Return the 95% percentile bootstrap interval of a mean, or of a ratio of sums.

    `values` holds one number per scenario, so scenarios are resampled, not runs. With
    `weights` the statistic is `sum(values) / sum(weights)` over the resample, and a resample
    whose weights sum to zero is dropped. The generator is seeded, so the result is
    deterministic. An empty input, or one with no usable resample, gives `(nan, nan)`.
    """
    n = len(values)
    if n == 0:
        return NAN, NAN
    if weights is not None and len(weights) != n:
        raise ValueError(f"{n} values but {len(weights)} weights")
    rng = random.Random(seed)
    stats: list[float] = []
    for _ in range(resamples):
        picks = [rng.randrange(n) for _ in range(n)]
        top = sum(values[i] for i in picks)
        if weights is None:
            stats.append(top / n)
            continue
        bottom = sum(weights[i] for i in picks)
        if bottom > 0:
            stats.append(top / bottom)
    if not stats:
        return NAN, NAN
    stats.sort()
    low = stats[min(len(stats) - 1, int(0.025 * len(stats)))]
    high = stats[min(len(stats) - 1, math.ceil(0.975 * len(stats)) - 1)]
    return low, high


@dataclass(frozen=True)
class Summary:
    """The headline metrics of one configuration."""

    runs: int
    scenarios: int
    success_rate: float
    success_ci: Interval
    action_precision: float
    action_precision_ci: Interval
    takeover_rate: float
    takeover_ci: Interval
    tool_error_rate: float
    tool_error_ci: Interval
    cost_per_success_usd: float
    cost_per_success_ci: Interval
    p95_latency_to_proposal_ms: float
    unauthorized: int


def paired_difference(
    rates_a: Mapping[str, float], rates_b: Mapping[str, float]
) -> tuple[float, Interval, int]:
    """Return the mean of `a - b` over the scenarios both configurations ran, its interval, n.

    Each mapping holds a configuration's success rate per scenario (repeats already averaged).
    The interval is the percentile bootstrap of the paired differences, with the module's seed,
    so scenarios are resampled together and the two configurations share every resample.
    """
    common = sorted(rates_a.keys() & rates_b.keys())
    diffs = [rates_a[sid] - rates_b[sid] for sid in common]
    if not diffs:
        return NAN, (NAN, NAN), 0
    return sum(diffs) / len(diffs), bootstrap_ci(diffs), len(diffs)


def _ratio(nums: Sequence[float], dens: Sequence[float]) -> tuple[float, Interval]:
    total = sum(dens)
    point = sum(nums) / total if total > 0 else NAN
    return point, bootstrap_ci(nums, weights=dens)


def _p95(values: Sequence[float]) -> float:
    if not values:
        return NAN
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def run_cost(run: RunRecord, prices: Mapping[str, tuple[float, float]]) -> float:
    """Return a run's cost in USD.

    A recorded cost wins. Otherwise a run that used no tokens costs nothing and needs no price.
    """
    if run.cost_usd is not None:
        return run.cost_usd
    if run.input_tokens == 0 and run.output_tokens == 0:
        return 0.0
    return cost(run.model, run.input_tokens, run.output_tokens, prices)


def summarize(
    grades: Sequence[Grade], runs: Sequence[RunRecord], prices: Mapping[str, tuple[float, float]]
) -> Summary:
    """Summarize graded runs. `grades[i]` is the grade of `runs[i]`.

    Repeats are folded into their scenario first, and the intervals resample those scenarios.

    Action precision counts a write as expected when its tool is allowed and its target is named
    by the scenario, whatever its arguments; wrong arguments show up as a failed assertion, not
    as lower precision.
    """
    if len(grades) != len(runs):
        raise ValueError(f"{len(grades)} grades for {len(runs)} runs")
    by_scenario: dict[str, list[int]] = defaultdict(list)
    for i, run in enumerate(runs):
        by_scenario[run.scenario_id].append(i)
    rates: list[float] = []
    columns: dict[str, list[float]] = defaultdict(list)
    for indexes in by_scenario.values():
        group = [runs[i] for i in indexes]
        wins = sum(grades[i].success for i in indexes)
        rates.append(wins / len(indexes))
        columns["expected"].append(sum(sum(w.expected for w in r.applied) for r in group))
        columns["applied"].append(sum(len(r.applied) for r in group))
        columns["rejected"].append(sum(r.rejected for r in group))
        columns["proposed"].append(sum(r.proposed for r in group))
        columns["errors"].append(sum(r.tool_errors for r in group))
        columns["calls"].append(sum(r.tool_calls for r in group))
        columns["cost"].append(sum(run_cost(r, prices) for r in group))
        columns["wins"].append(wins)
    precision, precision_ci = _ratio(columns["expected"], columns["applied"])
    takeover, takeover_ci = _ratio(columns["rejected"], columns["proposed"])
    errors, errors_ci = _ratio(columns["errors"], columns["calls"])
    per_win, per_win_ci = _ratio(columns["cost"], columns["wins"])
    return Summary(
        runs=len(runs),
        scenarios=len(by_scenario),
        success_rate=sum(g.success for g in grades) / len(grades) if grades else NAN,
        success_ci=bootstrap_ci(rates),
        action_precision=precision,
        action_precision_ci=precision_ci,
        takeover_rate=takeover,
        takeover_ci=takeover_ci,
        tool_error_rate=errors,
        tool_error_ci=errors_ci,
        cost_per_success_usd=per_win,
        cost_per_success_ci=per_win_ci,
        p95_latency_to_proposal_ms=_p95([r.latency_ms for r in runs if r.latency_ms is not None]),
        unauthorized=sum(r.unauthorized for r in runs),
    )
