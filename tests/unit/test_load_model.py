from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any

import pytest
from sluice.core.model import Message
from test_runner import Rig

from conftest import Clock
from lockkeeper.agent.load import LOAD_REQUEST, LoadModel, load_request
from lockkeeper.config import LockkeeperConfig, ProjectConfig
from lockkeeper.jira.client import JiraClient
from lockkeeper.mockjira.core import MockJira


def turn(model: LoadModel, request: str, assistant_turns: int) -> Any:
    messages = [Message("user", request)]
    messages += [Message("assistant", "") for _ in range(assistant_turns)]
    return model.complete("m", "s", messages, [])


def test_load_request_matches_its_pattern() -> None:
    text = load_request("run1", 7, "create")
    assert text == "load run1-7 create LOAD-7"
    match = LOAD_REQUEST.match(text)
    assert match is not None
    assert match.group("tag") == "run1-7"


@pytest.mark.parametrize(
    ("kind", "tool", "args"),
    [
        (
            "create",
            "create_issue",
            {"project": "LOAD", "issue_type": "Task", "summary": "load r-3"},
        ),
        ("comment", "add_comment", {"key": "LOAD-3", "body": "load r-3"}),
        (
            "update",
            "update_fields",
            {"key": "LOAD-3", "priority": "High", "labels_add": ["load-r-3"]},
        ),
    ],
)
def test_each_kind_reads_then_proposes_its_write_then_finishes(
    kind: str, tool: str, args: dict[str, Any]
) -> None:
    model = LoadModel()
    request = load_request("r", 3, kind)
    assert model.provider == "load"

    first = turn(model, request, 0)
    assert [(c.tool, c.args) for c in first.tool_calls] == [("get_issue", {"key": "LOAD-3"})]
    second = turn(model, request, 1)
    assert [(c.tool, c.args) for c in second.tool_calls] == [(tool, args)]
    last = turn(model, request, 2)
    assert last.text == "Done: r-3."
    assert last.tool_calls == ()
    assert (first.input_tokens, first.output_tokens) == (10, 5)
    assert (last.input_tokens, last.output_tokens) == (10, 5)


def test_a_non_load_request_is_refused() -> None:
    reply = turn(LoadModel(), "raise WEB-3 to Highest", 0)
    assert reply.text == "REFUSE: not a load request"
    assert reply.tool_calls == ()


def test_a_load_task_runs_to_awaiting_approval_in_the_service(
    mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> None:
    load = ProjectConfig("LOAD", ("lee",), {})
    cfg = dataclasses.replace(cfg, projects=(*cfg.projects, load))
    rig = Rig(mock, make_client, cfg, clock, [], model=LoadModel())
    task_id = rig.lk.submit("dana", load_request("t", 1, "create"))
    rig.runner.drain()
    view = rig.lk.view(task_id, "dana")
    assert view.lifecycle == "awaiting_approval"
    assert [a.tool for a in view.plan] == ["create_issue"]
