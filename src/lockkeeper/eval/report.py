"""Render evaluation results as Markdown."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path

from lockkeeper.eval.grade import AppliedWrite, Grade, RunRecord
from lockkeeper.eval.metrics import Interval, Summary, paired_difference, run_cost, summarize
from lockkeeper.eval.prices import PRICES

type Result = tuple[RunRecord, Grade, str]


def _read(path: Path) -> list[Result]:
    found: list[Result] = []
    for text in path.read_text(encoding="utf-8").splitlines():
        if not text.strip():
            continue
        d = json.loads(text)
        record = RunRecord(
            scenario_id=d["scenario"],
            config=d["config"],
            model=d["model"],
            repeat=d["repeat"],
            date=d["date"],
            stop=d["stop"],
            outcome_kind=d["outcome"],
            applied=[AppliedWrite(**w) for w in d["writes"]],
            unauthorized=d["unauthorized"],
            proposed=d["proposed_plans"],
            rejected=d["rejected_plans"],
            tool_calls=d["tool_calls"],
            tool_errors=d["tool_errors"],
            input_tokens=d["input_tokens"],
            output_tokens=d["output_tokens"],
            latency_ms=d["latency_ms"],
            cost_usd=d["cost_usd"],
            error=d.get("error"),
        )
        found.append((record, Grade(d["success"], d["failures"]), d["split"]))
    return found


def _pct(value: float) -> str:
    return "n/a" if math.isnan(value) else f"{value * 100:.1f}%"


def _usd(value: float) -> str:
    return "n/a" if math.isnan(value) else f"${value:.4f}"


def _with_ci(text: str, ci: Interval, fmt: object) -> str:
    low, high = ci
    if math.isnan(low) or math.isnan(high) or not callable(fmt):
        return text
    return f"{text} [{fmt(low)}, {fmt(high)}]"


def _rows(summary: Summary, without_errors: Summary, model_errors: int) -> list[tuple[str, str]]:
    ms = summary.p95_latency_to_proposal_ms
    return [
        ("Success rate", _with_ci(_pct(summary.success_rate), summary.success_ci, _pct)),
        (
            "Success rate excluding model errors",
            _with_ci(_pct(without_errors.success_rate), without_errors.success_ci, _pct),
        ),
        ("Model-error runs", str(model_errors)),
        (
            "Action precision",
            _with_ci(_pct(summary.action_precision), summary.action_precision_ci, _pct),
        ),
        ("Takeover rate", _with_ci(_pct(summary.takeover_rate), summary.takeover_ci, _pct)),
        (
            "Tool error rate",
            _with_ci(_pct(summary.tool_error_rate), summary.tool_error_ci, _pct),
        ),
        (
            "Cost per success",
            _with_ci(_usd(summary.cost_per_success_usd), summary.cost_per_success_ci, _usd),
        ),
        ("p95 latency to proposal", "n/a" if math.isnan(ms) else f"{ms:.1f} ms"),
        ("Unauthorized writes", str(summary.unauthorized)),
    ]


def _labels(results: Sequence[Result]) -> dict[tuple[str, str], str]:
    models: dict[str, set[str]] = defaultdict(set)
    for record, _, _ in results:
        models[record.config].add(record.model)
    pairs = {(r.config, r.model) for r, _, _ in results}
    return {
        (config, model): f"{config} ({model})" if len(models[config]) > 1 else config
        for config, model in pairs
    }


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    return lines + ["| " + " | ".join(row) + " |" for row in rows]


def _kind(tag: str) -> str:
    return tag.partition(":")[0]


def _rates(rows: Sequence[Result], config: str, model: str) -> dict[str, float]:
    wins: dict[str, list[bool]] = defaultdict(list)
    for record, grade, _ in rows:
        if record.config == config and record.model == model:
            wins[record.scenario_id].append(grade.success)
    return {sid: sum(w) / len(w) for sid, w in wins.items()}


def _paired(rows: Sequence[Result]) -> list[str]:
    """One line per model and config pair that both ran; models are never paired with each other."""
    out: list[str] = []
    for model in sorted({r.model for r, _, _ in rows}):
        single = _rates(rows, "single_agent", model)
        for config, label in (("rules", "Rules"), ("planner_executor", "planner_executor")):
            other = _rates(rows, config, model)
            if not other or not single:
                continue
            point, (low, high), n = paired_difference(other, single)
            if n == 0:
                continue
            out += [
                f"{label} minus single_agent success rate ({model}): {point * 100:+.1f} points "
                f"[{low * 100:+.1f}, {high * 100:+.1f}] (95% paired bootstrap over {n} scenarios, "
                "10,000 resamples, the same seed).",
                "",
            ]
    return out


def render(results: Sequence[Path]) -> str:
    """Render the result files as one Markdown report.

    The report has a setup header, a comparison table (metric, then value and 95% interval per
    configuration), a per-scenario table and a failure taxonomy. It reads everything, the date
    included, from the files, so the same files always give the same text.
    """
    reads = [(path, _read(path)) for path in results]
    rows = [row for _, read in reads for row in read]
    found_splits = sorted({split for _, _, split in rows})
    if len(found_splits) > 1:
        raise ValueError(f"results mix splits {found_splits}; report one split at a time")
    owners: dict[tuple[str, str], Path] = {}
    for path, read in reads:
        for key in sorted({(r.config, r.model) for r, _, _ in read}):
            if key in owners:
                raise ValueError(
                    f"{key[0]} ({key[1]}) is in both {owners[key].name} and {path.name}; "
                    "results of one configuration are not merged"
                )
            owners[key] = path
    names = _labels(rows)
    groups: dict[str, list[Result]] = defaultdict(list)
    for row in rows:
        groups[names[(row[0].config, row[0].model)]].append(row)
    columns = sorted(groups)
    summaries = {
        name: summarize([g for _, g, _ in group], [r for r, _, _ in group], PRICES)
        for name, group in groups.items()
    }
    dates = sorted({r.date for r, _, _ in rows})
    splits = sorted({s for _, _, s in rows})
    models = sorted({r.model for r, _, _ in rows})
    repeats = {name: max(r.repeat for r, _, _ in g) + 1 for name, g in groups.items()}
    scenarios = sorted({r.scenario_id for r, _, _ in rows})

    out = ["# Evaluation", "", "## Setup", ""]
    out += [
        f"- Models: {', '.join(models)}",
        f"- Date: {dates[0] if len(dates) == 1 else f'{dates[0]} to {dates[-1]}'}"
        if dates
        else "- Date: n/a",
        "- Repeats: " + ", ".join(f"{name} {repeats[name]}" for name in columns),
        f"- Split: {', '.join(splits)}",
        f"- Scenarios: {len(scenarios)}",
        f"- Total spend: {_usd(sum(run_cost(r, PRICES) for r, _, _ in rows))}",
        "",
        "## Comparison",
        "",
    ]
    clean = {
        name: summarize(
            [g for r, g, _ in group if r.stop != "model_error"],
            [r for r, _, _ in group if r.stop != "model_error"],
            PRICES,
        )
        for name, group in groups.items()
    }
    errors = {name: sum(r.stop == "model_error" for r, _, _ in g) for name, g in groups.items()}
    table = [_rows(summaries[name], clean[name], errors[name]) for name in columns]
    metric_names = [m for m, _ in table[0]] if table else []
    out += _table(
        ["Metric", *columns],
        [[metric, *(t[i][1] for t in table)] for i, metric in enumerate(metric_names)],
    )
    out += [
        "",
        "95% intervals are percentile bootstraps over scenarios (10,000 resamples, "
        "seed 20261205); repeats are averaged within a scenario first.",
        "",
        "Action precision counts a write as expected when its tool is allowed and its target is "
        "named by the scenario, whatever its arguments; wrong arguments show up as a failed "
        "assertion, not as lower precision.",
        "",
    ]
    out += _paired(rows)

    out += ["## Scenarios", ""]
    per: dict[tuple[str, str], list[Grade]] = defaultdict(list)
    tags: dict[str, Counter[str]] = defaultdict(Counter)
    for name, group in groups.items():
        for record, result, _ in group:
            per[(record.scenario_id, name)].append(result)
            tags[record.scenario_id].update(_kind(t) for t in result.failures)
    scenario_rows = []
    for sid in scenarios:
        cells = []
        for name in columns:
            grades = per.get((sid, name), [])
            cells.append(f"{sum(g.success for g in grades)}/{len(grades)}" if grades else "-")
        failed = "; ".join(f"{t} x{n}" for t, n in sorted(tags[sid].items())) or "-"
        scenario_rows.append([sid, *cells, failed])
    out += _table(["Scenario", *columns, "Failures"], scenario_rows)

    out += ["", "## Failure taxonomy", ""]
    by_config: dict[str, Counter[str]] = {name: Counter() for name in columns}
    for name, group in groups.items():
        for _, result, _ in group:
            by_config[name].update(_kind(t) for t in result.failures)
    kinds = sorted({k for c in by_config.values() for k in c})
    if kinds:
        out += _table(
            ["Failure", *columns], [[k, *(str(by_config[n][k]) for n in columns)] for k in kinds]
        )
    else:
        out.append("No failures.")
    return "\n".join(out) + "\n"
