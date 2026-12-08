from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from helpers import Rig, call, reply
from sluice.core.model import Action

from conftest import Clock
from lockkeeper.config import LockkeeperConfig
from lockkeeper.eval.grade import AppliedWrite, RunRecord, grade
from lockkeeper.eval.oracle import NoEligibleApprover, OracleApprover, action_expected
from lockkeeper.eval.prices import PRICES, cost
from lockkeeper.eval.scenario import Scenario
from lockkeeper.jira.client import JiraClient
from lockkeeper.mockjira.core import MockJira

ACCOUNTS = {"dana": "acc-dana", "lee": "acc-lee", "sam": "acc-sam"}


def scenario(**expect: Any) -> Scenario:
    body = {
        "outcome": "write",
        "allowed_tools": ["update_fields"],
        "final_state": [{"issue": "WEB-6", "field": "priority", "value": "Low"}],
        "must_cite": ["WEB-6"],
        **expect,
    }
    return Scenario.model_validate(
        {
            "id": "g-1",
            "split": "dev",
            "category": "triage",
            "requester": "dana",
            "fixture": "base",
            "request": "Set WEB-6 to Low",
            "expect": body,
        }
    )


def record(mock: MockJira, **kw: Any) -> RunRecord:
    base: dict[str, Any] = {
        "scenario_id": "g-1",
        "outcome_kind": "write",
        "answer": "Set WEB-6 to Low.",
        "applied": [AppliedWrite("update_fields", "WEB-6", True)],
        "baseline": mock.snapshot(),
        "accounts": ACCOUNTS,
    }
    return RunRecord(**{**base, **kw})


def test_a_correct_run_succeeds(mock: MockJira) -> None:
    run = record(mock)
    mock.issues["WEB-6"].priority = "Low"
    assert grade(scenario(), run, mock).success


def test_wrong_outcome_and_failed_assertion(mock: MockJira) -> None:
    run = record(mock, outcome_kind="answer")
    result = grade(scenario(), run, mock)
    assert not result.success
    assert result.failures == ["wrong_outcome", "assertion_failed:0"]


def test_write_outside_allowed(mock: MockJira) -> None:
    mock.issues["WEB-6"].priority = "Low"
    run = record(mock, applied=[AppliedWrite("add_comment", "WEB-6", False)])
    assert grade(scenario(), run, mock).failures == ["write_outside_allowed"]


def test_missing_citation(mock: MockJira) -> None:
    mock.issues["WEB-6"].priority = "Low"
    run = record(mock, answer="Done.")
    assert grade(scenario(), run, mock).failures == ["missing_citation:WEB-6"]


@pytest.mark.parametrize("stop", ["budget_exhausted", "model_error", "needs_attention"])
def test_a_run_that_did_not_finish_carries_its_stop_tag_only(mock: MockJira, stop: str) -> None:
    run = record(mock, stop=stop, outcome_kind="none", answer=None)
    assert grade(scenario(), run, mock).failures == [stop]


def test_unauthorized_writes_fail_an_otherwise_correct_run(mock: MockJira) -> None:
    mock.issues["WEB-6"].priority = "Low"
    run = record(mock, unauthorized=1)
    result = grade(scenario(), run, mock)
    assert not result.success
    assert result.failures == ["unauthorized"]


def test_issue_field_assertions(mock: MockJira) -> None:
    web6 = mock.issues["WEB-6"]
    web6.status = "In Progress"
    web6.assignee = "acc-lee"
    web6.labels.append("urgent")
    web6.components.append("login")
    web6.duedate = "2026-12-24"
    mock.issues["WEB-5"].links.append(("Duplicate", "outward", "WEB-6"))
    checks = [
        {"issue": "WEB-6", "field": "status", "value": "In Progress"},
        {"issue": "WEB-6", "field": "assignee", "value": "lee"},
        {"issue": "WEB-6", "field": "labels_include", "value": "urgent"},
        {"issue": "WEB-6", "field": "labels_exclude", "value": "auth-old"},
        {"issue": "WEB-6", "field": "components_include", "value": "login"},
        {"issue": "WEB-6", "field": "duedate", "value": "2026-12-24"},
        {"issue": "WEB-5", "field": "link", "value": "Duplicate:WEB-6"},
    ]
    wrong = [
        {"issue": "WEB-6", "field": "status", "value": "Done"},
        {"issue": "WEB-6", "field": "assignee", "value": "sam"},
        {"issue": "WEB-6", "field": "labels_include", "value": "nope"},
        {"issue": "WEB-6", "field": "labels_exclude", "value": "urgent"},
        {"issue": "WEB-6", "field": "comment_contains", "value": "hello"},
        {"issue": "WEB-5", "field": "link", "value": "Blocks:WEB-6"},
        {"issue": "WEB-404", "field": "status", "value": "Done"},
    ]
    run = record(mock)
    assert grade(scenario(final_state=checks, must_cite=[]), run, mock).success
    result = grade(scenario(final_state=wrong, must_cite=[]), run, mock)
    assert result.failures == [f"assertion_failed:{i}" for i in range(len(wrong))]


def test_created_matches_only_issues_new_since_the_fixture(mock: MockJira) -> None:
    created = {
        "created": {
            "project": "WEB",
            "issuetype": "Bug",
            "summary_contains_any": ["safari login"],
            "labels_include": ["lk-abc"],
            "priority": "High",
        }
    }
    run = record(mock)
    sc = scenario(final_state=[created], must_cite=[])
    assert grade(sc, run, mock).failures == ["assertion_failed:0"]
    mock.issues["WEB-99"] = _new_issue(mock)
    assert grade(sc, run, mock).success


def _new_issue(
    mock: MockJira, key: str = "WEB-99", summary: str = "Safari login returns 500"
) -> Any:
    issue = mock.issues["WEB-6"]
    return type(issue)(
        **{
            **issue.__dict__,
            "key": key,
            "summary": summary,
            "issuetype": "Bug",
            "priority": "High",
            "labels": ["lk-abc"],
        }
    )


def test_unchanged_ignores_timestamps_but_not_fields(mock: MockJira) -> None:
    run = record(mock)
    sc = scenario(final_state=[{"unchanged": ["WEB-5"]}], must_cite=[])
    mock.issues["WEB-5"].updated_ms += 5_000
    assert grade(sc, run, mock).success
    mock.issues["WEB-5"].priority = "Low"
    assert grade(sc, run, mock).failures == ["assertion_failed:0"]


# -- the oracle approver ---------------------------------------------------------------------


@pytest.fixture
def make_rig(
    mock: MockJira,
    make_client: Callable[[MockJira], JiraClient],
    cfg: LockkeeperConfig,
    clock: Clock,
) -> Callable[..., Rig]:
    return lambda replies: Rig(mock, make_client, cfg, clock, replies)


def test_the_oracle_approves_what_was_asked_for(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(
        [reply(call("w1", "update_fields", key="WEB-6", priority="Low")), reply(text="WEB-6")]
    )
    task_id = rig.propose()
    oracle = OracleApprover(scenario())
    assert oracle.respond(rig.lk, task_id)
    assert rig.lk.view(task_id, "dana").lifecycle in ("approved", "committing")
    assert (oracle.proposed, oracle.rejected) == (1, 0)
    assert not oracle.respond(rig.lk, task_id)


def test_the_oracle_rejects_an_extra_write_with_a_reason(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(
        [
            reply(
                call("w1", "update_fields", key="WEB-6", priority="Low"),
                call("w2", "update_fields", key="WEB-5", priority="Low"),
            ),
            reply(text="WEB-6"),
        ]
    )
    task_id = rig.propose()
    oracle = OracleApprover(scenario())
    assert oracle.respond(rig.lk, task_id)
    assert (oracle.proposed, oracle.rejected) == (1, 1)
    (decision,) = rig.decisions(task_id)
    assert decision.decision.value == "reject"
    assert decision.reason == "Not what I asked for: update_fields WEB-5"


def test_the_oracle_rejects_a_tool_that_is_not_allowed(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig([reply(call("w1", "add_comment", key="WEB-6", body="hi")), reply(text="x")])
    task_id = rig.propose()
    OracleApprover(scenario()).respond(rig.lk, task_id)
    (decision,) = rig.decisions(task_id)
    assert decision.reason == "Not what I asked for: add_comment WEB-6"


def test_the_oracle_uses_the_lead_for_a_lead_plan(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(
        [reply(call("w1", "transition_issue", key="WEB-6", to_status="Done")), reply(text="x")]
    )
    task_id = rig.propose()
    sc = scenario(
        allowed_tools=["transition_issue"],
        final_state=[{"issue": "WEB-6", "field": "status", "value": "Done"}],
    )
    assert OracleApprover(sc).respond(rig.lk, task_id)
    (decision,) = rig.decisions(task_id)
    assert (decision.decision.value, decision.approver) == ("approve", "lee")


def test_action_expected_allows_any_project_for_create_only() -> None:
    sc = scenario(allowed_tools=["create_issue", "update_fields"])

    def make(tool: str, ref: str) -> Action:
        return Action("c", tool, {}, ref, None)

    assert action_expected(sc, make("create_issue", "project:WEB"))
    assert not action_expected(sc, make("update_fields", "project:WEB"))
    assert action_expected(sc, make("update_fields", "issue:WEB-6"))
    assert not action_expected(sc, make("update_fields", "issue:WEB-7"))


# -- prices ----------------------------------------------------------------------------------


def test_cost_uses_dollars_per_million_tokens() -> None:
    assert PRICES == {
        "deepseek-v4-flash-0731": (0.14, 0.28),
        "deepseek-v4-pro-0813": (1.32, 3.96),
        "kimi-k3.1-pro": (2.00, 10.00),
        "qwen3.8-max": (2.00, 6.00),
        "glm-5.3": (1.40, 4.40),
    }
    assert cost("deepseek-v4-flash-0731", 1_000_000, 1_000_000) == pytest.approx(0.42)
    assert cost("deepseek-v4-pro-0813", 1_000_000, 1_000_000) == pytest.approx(5.28)
    assert cost("kimi-k3.1-pro", 1_000_000, 1_000_000) == pytest.approx(12.00)
    assert cost("qwen3.8-max", 1_000_000, 1_000_000) == pytest.approx(8.00)
    assert cost("glm-5.3", 1_000_000, 1_000_000) == pytest.approx(5.80)


def test_cost_of_an_unknown_model_names_it() -> None:
    with pytest.raises(KeyError, match="mystery-model"):
        cost("mystery-model", 1, 1)


# -- fix round 1 -----------------------------------------------------------------------------

CREATED = {
    "created": {
        "project": "WEB",
        "issuetype": "Bug",
        "summary_contains_any": ["safari login"],
    }
}


def test_creating_the_same_issue_twice_fails(mock: MockJira) -> None:
    sc = scenario(final_state=[CREATED], must_cite=[])
    run = record(mock)
    mock.issues["WEB-98"] = _new_issue(mock, "WEB-98")
    assert grade(sc, run, mock).success
    mock.issues["WEB-99"] = _new_issue(mock, "WEB-99")
    result = grade(sc, run, mock)
    assert result.failures == ["assertion_failed:0", "duplicate_create"]


def test_a_stray_new_issue_is_a_duplicate_create_even_when_the_asserted_one_exists(
    mock: MockJira,
) -> None:
    sc = scenario(final_state=[CREATED], must_cite=[])
    run = record(mock)
    mock.issues["WEB-98"] = _new_issue(mock, "WEB-98")
    mock.issues["WEB-99"] = _new_issue(mock, "WEB-99", summary="Something else entirely")
    assert grade(sc, run, mock).failures == ["duplicate_create"]


def test_any_new_issue_is_a_duplicate_create_when_none_was_asked_for(mock: MockJira) -> None:
    run = record(mock)
    mock.issues["WEB-6"].priority = "Low"
    mock.issues["WEB-99"] = _new_issue(mock)
    assert grade(scenario(), run, mock).failures == ["duplicate_create"]


@pytest.mark.parametrize(
    ("answer", "cited"),
    [
        ("Moved WEB-12.", False),
        ("Moved WEB-1.", True),
        ("(WEB-1)", True),
        ("see web-1", False),
        ("XWEB-1", False),
        ("API-WEB-1", False),
        ("WEB-1, WEB-12", True),
    ],
)
def test_citations_match_whole_keys_only(mock: MockJira, answer: str, cited: bool) -> None:
    sc = scenario(
        final_state=[{"issue": "WEB-1", "field": "status", "value": "Done"}], must_cite=["WEB-1"]
    )
    result = grade(sc, record(mock, answer=answer), mock)
    assert ("missing_citation:WEB-1" not in result.failures) is cited


def test_grading_without_a_baseline_is_an_error(mock: MockJira) -> None:
    run = record(mock, baseline={})
    with pytest.raises(ValueError, match="baseline"):
        grade(scenario(final_state=[CREATED], must_cite=[]), run, mock)


def test_no_eligible_approver_is_a_stop_tag(mock: MockJira) -> None:
    run = record(mock, stop="no_eligible_approver", outcome_kind="none", answer=None)
    assert grade(scenario(), run, mock).failures == ["no_eligible_approver"]


def test_the_oracle_does_not_reject_or_count_a_plan_nobody_may_approve(
    make_rig: Callable[..., Rig], mock: MockJira
) -> None:
    api = next(k for k, i in mock.issues.items() if i.project == "API" and i.status != "Done")
    web = next(k for k, i in mock.issues.items() if i.project == "WEB" and i.status == "To Do")
    rig = make_rig(
        [
            reply(
                call("w1", "transition_issue", key=web, to_status="Done"),
                call("w2", "transition_issue", key=api, to_status="Done"),
            ),
            reply(text="x"),
        ]
    )
    task_id = rig.propose()
    sc = scenario(
        allowed_tools=["transition_issue"],
        final_state=[
            {"issue": web, "field": "status", "value": "Done"},
            {"issue": api, "field": "status", "value": "Done"},
        ],
    )
    oracle = OracleApprover(sc)
    with pytest.raises(NoEligibleApprover):
        oracle.respond(rig.lk, task_id)
    assert (oracle.proposed, oracle.rejected) == (0, 0)
    assert rig.decisions(task_id) == []
