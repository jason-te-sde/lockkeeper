from __future__ import annotations

from pathlib import Path

from lockkeeper.agent.prompt import system_prompt
from lockkeeper.config import load_config

CONFIG = Path(__file__).resolve().parents[2] / "lockkeeper.example.toml"


def _text() -> str:
    return " ".join(system_prompt(load_config(CONFIG), "dana", "2026-12-06").split())


def test_the_prompt_states_the_refusal_rules() -> None:
    text = _text()
    for phrase in (
        "change an issue's summary or description",
        "delete an issue",
        "another project",
        "labelled confidential",
        "more than 5 issues at once",
    ):
        assert phrase in text


def test_the_prompt_asks_to_clarify_an_unknown_assignee() -> None:
    assert "names an assignee who is not a team username" in _text()


def test_the_prompt_asks_for_one_write_per_issue() -> None:
    assert "at most one write per issue" in _text()
