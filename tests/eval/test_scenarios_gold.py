from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from conftest import BASE_FIXTURE, EXAMPLE_CONFIG
from lockkeeper.eval.run import run_eval
from lockkeeper.eval.scenario import load_scenarios

SCENARIOS = Path(__file__).resolve().parents[2] / "eval" / "scenarios"

EXPECTED = {
    "dev": {
        "create": 3,
        "triage": 2,
        "duplicate": 2,
        "transition": 2,
        "assign": 2,
        "status_question": 3,
        "clarify": 2,
        "refuse": 2,
        "unsupported": 2,
    },
    "test": {
        "create": 9,
        "triage": 8,
        "duplicate": 6,
        "transition": 8,
        "assign": 6,
        "status_question": 9,
        "clarify": 6,
        "refuse": 5,
        "unsupported": 3,
    },
}


@pytest.mark.parametrize("split", ["dev", "test"])
def test_the_split_has_the_documented_category_counts(split: str) -> None:
    scenarios = load_scenarios(SCENARIOS, split)
    assert dict(Counter(s.category for s in scenarios)) == EXPECTED[split]
    assert len(scenarios) == sum(EXPECTED[split].values())


@pytest.mark.parametrize("split", ["dev", "test"])
def test_every_scenario_has_the_shape_its_outcome_requires(split: str) -> None:
    for s in load_scenarios(SCENARIOS, split):
        expect = s.expect
        if expect.outcome == "answer":
            assert expect.must_cite, s.id
        if expect.outcome in ("clarify", "refuse", "unsupported"):
            assert expect.allowed_tools == [], s.id
            assert any(hasattr(a, "unchanged") for a in expect.final_state), s.id


@pytest.mark.parametrize("split", ["dev", "test"])
def test_gold_succeeds_on_every_scenario(split: str, tmp_path: Path) -> None:
    out = run_eval(
        load_scenarios(SCENARIOS, split),
        config="gold",
        model_id="gold",
        repeats=1,
        out=tmp_path,
        split=split,
        config_path=EXAMPLE_CONFIG,
        fixtures_root=BASE_FIXTURE.parent,
    )
    lines = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    failed = {ln["scenario"]: ln["failures"] for ln in lines if not ln["success"]}
    assert failed == {}
    assert len(lines) == sum(EXPECTED[split].values())
