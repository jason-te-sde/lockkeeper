from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from lockkeeper.eval.scenario import Scenario, load_scenarios

VALID = """
id: t-1
split: dev
category: triage
requester: dana
fixture: base
request: Set WEB-6 to Low
expect:
  outcome: write
  allowed_tools: [update_fields]
  final_state:
    - {issue: WEB-6, field: priority, value: Low}
    - {created: {project: WEB, issuetype: Bug, summary_contains_any: [Safari]}}
    - {unchanged: [WEB-5]}
  must_cite: [WEB-6]
gold:
  - - {tool: update_fields, args: {key: WEB-6, priority: Low}}
"""


def put(root: Path, name: str, text: str, split: str = "dev") -> None:
    folder = root / split
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")


def test_a_valid_scenario_loads_with_its_three_assertion_kinds(tmp_path: Path) -> None:
    put(tmp_path, "a.yaml", VALID)
    (scenario,) = load_scenarios(tmp_path, "dev")
    assert scenario.id == "t-1"
    assert len(scenario.expect.final_state) == 3
    assert scenario.gold[0][0].tool == "update_fields"


def test_unknown_keys_are_rejected_at_every_level() -> None:
    base: dict[str, Any] = {
        "id": "x",
        "split": "dev",
        "category": "triage",
        "requester": "dana",
        "fixture": "base",
        "request": "r",
        "expect": {"outcome": "write", "allowed_tools": []},
    }
    Scenario.model_validate(base)
    with pytest.raises(ValidationError):
        Scenario.model_validate({**base, "surprise": 1})
    with pytest.raises(ValidationError):
        Scenario.model_validate({**base, "expect": {**base["expect"], "surprise": 1}})
    bad = {**base["expect"], "final_state": [{"issue": "WEB-1", "field": "status", "extra": 1}]}
    with pytest.raises(ValidationError):
        Scenario.model_validate({**base, "expect": bad})


def test_unknown_category_and_outcome_are_rejected() -> None:
    base: dict[str, Any] = {
        "id": "x",
        "split": "dev",
        "category": "triage",
        "requester": "dana",
        "fixture": "base",
        "request": "r",
        "expect": {"outcome": "write", "allowed_tools": []},
    }
    with pytest.raises(ValidationError):
        Scenario.model_validate({**base, "category": "poetry"})
    with pytest.raises(ValidationError):
        Scenario.model_validate({**base, "expect": {"outcome": "none", "allowed_tools": []}})


def test_a_scenario_in_the_wrong_split_is_refused(tmp_path: Path) -> None:
    put(tmp_path, "a.yaml", VALID.replace("split: dev", "split: test"))
    with pytest.raises(ValueError, match="split"):
        load_scenarios(tmp_path, "dev")


def test_duplicate_ids_are_refused_and_files_load_in_name_order(tmp_path: Path) -> None:
    put(tmp_path, "b.yaml", VALID.replace("t-1", "t-2"))
    put(tmp_path, "a.yaml", VALID)
    assert [s.id for s in load_scenarios(tmp_path, "dev")] == ["t-1", "t-2"]
    put(tmp_path, "c.yaml", VALID)
    with pytest.raises(ValueError, match="duplicate"):
        load_scenarios(tmp_path, "dev")


def test_a_missing_split_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="test"):
        load_scenarios(tmp_path, "test")
