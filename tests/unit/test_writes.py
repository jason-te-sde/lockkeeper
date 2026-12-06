from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from helpers import IDEM, LABEL, MARKER, confidential_key, ours, prepare, todo_key
from sluice.core.model import Action
from sluice.tools import (
    ActionRefused,
    OutcomeUnknown,
    PrepareError,
    TargetChanged,
    ToolRegistry,
)

from conftest import Clock
from lockkeeper.jira.client import JiraClient
from lockkeeper.jira.gateway import JiraGateway, make_write_client  # noqa: F401
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.tools import writes
from lockkeeper.tools.registry import build_registry
from lockkeeper.tools.writes import WRITE_SPECS, comment_marker, idem_label


@pytest.fixture
def reg(gw: JiraGateway) -> ToolRegistry:
    return build_registry(gw)


def test_specs_are_the_six_write_tools_in_order() -> None:
    assert [s.name for s in WRITE_SPECS] == [
        "create_issue",
        "update_fields",
        "add_comment",
        "transition_issue",
        "assign_issue",
        "link_issues",
    ]


def test_markers_derive_from_the_first_twelve_characters() -> None:
    assert idem_label(IDEM) == LABEL
    assert comment_marker(IDEM) == MARKER


def test_registry_holds_reads_and_the_six_writes(reg: ToolRegistry) -> None:
    assert {s.name for s in reg.specs()} == {
        "search_issues",
        "get_issue",
        "create_issue",
        "update_fields",
        "add_comment",
        "transition_issue",
        "assign_issue",
        "link_issues",
    }


# -- create_issue -----------------------------------------------------------------------------


def test_create_issue_executes_with_the_idempotency_label(
    reg: ToolRegistry, mock: MockJira
) -> None:
    action = prepare(
        reg,
        "create_issue",
        project="WEB",
        issue_type="Bug",
        summary="Footer overlaps",
        description="line one\n\nline two",
        priority="High",
        labels=["ui"],
        components=["login"],
    )
    assert (action.target_ref, action.target_version) == ("project:WEB", None)
    key = reg.execute(action, IDEM)
    issue = mock.issues[key]
    assert issue.project == "WEB"
    assert issue.issuetype == "Bug"
    assert issue.summary == "Footer overlaps"
    assert issue.description == "line one\n\nline two"
    assert issue.priority == "High"
    assert issue.labels == ["ui", LABEL]
    assert issue.components == ["login"]
    assert [w.actor for w in mock.writes] == ["lockkeeper"]


@pytest.mark.parametrize(
    "args",
    [
        {"project": "HR"},
        {"project": "OPS"},
        {"project": "NOPE"},
        {"project": "WEB", "labels": ["confidential"]},
        {"project": "WEB", "labels": ["lk-abc"]},
    ],
)
def test_create_issue_refuses_restricted_inputs_at_prepare(
    reg: ToolRegistry, mock: MockJira, args: dict[str, Any]
) -> None:
    with pytest.raises(PrepareError):
        prepare(reg, "create_issue", issue_type="Task", summary="x", **args)
    assert mock.writes == []


def test_create_issue_validates_arguments(reg: ToolRegistry) -> None:
    for bad in (
        {"summary": ""},
        {"summary": "x" * 256},
        {"issue_type": "Epic"},
        {"priority": "Urgent"},
        {"extra": 1},
    ):
        args: dict[str, Any] = {"project": "WEB", "issue_type": "Task", "summary": "ok", **bad}
        with pytest.raises(PrepareError):
            prepare(reg, "create_issue", **args)


# -- update_fields ----------------------------------------------------------------------------


def test_update_fields_sets_each_field(reg: ToolRegistry, mock: MockJira, clock: Clock) -> None:
    action = prepare(
        reg,
        "update_fields",
        key="WEB-1",
        priority="Highest",
        labels_add=["urgent"],
        labels_remove=["ui"],
        components=["checkout"],
        duedate="2026-12-31",
    )
    assert action.target_ref == "issue:WEB-1"
    assert action.target_version == mock.issues["WEB-1"].updated
    reg.execute(action, IDEM)
    issue = mock.issues["WEB-1"]
    assert issue.priority == "Highest"
    assert issue.labels == ["browser", "urgent"]
    assert issue.components == ["checkout"]
    assert issue.duedate == "2026-12-31"


def test_update_fields_needs_at_least_one_field(reg: ToolRegistry) -> None:
    with pytest.raises(PrepareError):
        prepare(reg, "update_fields", key="WEB-1")


@pytest.mark.parametrize(
    "extra",
    [{"labels_add": ["lk-abc"]}, {"labels_remove": ["lk-abc"]}, {"labels_add": ["confidential"]}],
)
def test_update_fields_refuses_reserved_labels(reg: ToolRegistry, extra: dict[str, Any]) -> None:
    with pytest.raises(PrepareError):
        prepare(reg, "update_fields", key="WEB-1", **extra)


def test_concurrent_edit_before_the_version_check_raises_target_changed(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "update_fields", key="WEB-2", priority="Low")
    clock.advance(1_000)
    mock.faults.add(
        Fault("concurrent_edit", "GET", r"/rest/api/3/issue/WEB-2", edit={"priority": "High"})
    )
    with pytest.raises(TargetChanged) as info:
        reg.execute(action, IDEM)
    assert info.value.current_version == mock.issues["WEB-2"].updated
    assert info.value.current_version != action.target_version
    assert ours(mock) == []
    assert mock.issues["WEB-2"].priority == "High"


# -- restricted content -----------------------------------------------------------------------

_WRITE_ARGS: dict[str, dict[str, Any]] = {
    "update_fields": {"priority": "Low"},
    "add_comment": {"body": "hello"},
    "transition_issue": {"to_status": "Done"},
    "assign_issue": {"assignee": "lee"},
}


@pytest.mark.parametrize("tool", sorted(_WRITE_ARGS))
@pytest.mark.parametrize("which", ["OPS-1", "HR-1", "confidential"])
def test_writes_to_restricted_issues_are_refused_at_prepare(
    reg: ToolRegistry, mock: MockJira, tool: str, which: str
) -> None:
    key = confidential_key(mock) if which == "confidential" else which
    with pytest.raises(PrepareError):
        prepare(reg, tool, key=key, **_WRITE_ARGS[tool])
    assert mock.writes == []


@pytest.mark.parametrize("bad", ["HR-1", "OPS-1", "confidential"])
def test_link_issues_refuses_restricted_ends_at_prepare(
    reg: ToolRegistry, mock: MockJira, bad: str
) -> None:
    other = confidential_key(mock) if bad == "confidential" else bad
    for a, b in (("WEB-1", other), (other, "WEB-1")):
        with pytest.raises(PrepareError):
            prepare(reg, "link_issues", from_key=a, to_key=b, link_type="Relates")
    assert mock.writes == []


@pytest.mark.parametrize("tool", sorted(_WRITE_ARGS))
def test_issue_that_becomes_restricted_after_prepare_is_refused(
    reg: ToolRegistry, mock: MockJira, clock: Clock, tool: str
) -> None:
    action = prepare(reg, tool, key="WEB-3", **_WRITE_ARGS[tool])
    clock.advance(1_000)
    mock.faults.add(
        Fault(
            "concurrent_edit",
            "GET",
            r"/rest/api/3/issue/WEB-3",
            edit={"labels_add": ["confidential"]},
        )
    )
    with pytest.raises(ActionRefused, match="restricted"):
        reg.execute(action, IDEM)
    assert ours(mock) == []


def test_to_key_that_becomes_restricted_after_prepare_is_refused(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "link_issues", from_key="WEB-1", to_key="WEB-2", link_type="Relates")
    clock.advance(1_000)
    mock.faults.add(
        Fault(
            "concurrent_edit",
            "GET",
            r"/rest/api/3/issue/WEB-2",
            edit={"labels_add": ["confidential"]},
        )
    )
    with pytest.raises(ActionRefused, match="restricted"):
        reg.execute(action, IDEM)
    assert ours(mock) == []


# -- add_comment ------------------------------------------------------------------------------


def test_add_comment_appends_the_marker_as_the_final_paragraph(
    reg: ToolRegistry, mock: MockJira
) -> None:
    action = prepare(reg, "add_comment", key="WEB-1", body="Looks like a regression.")
    comment_id = reg.execute(action, IDEM)
    stored = mock.issues["WEB-1"].comments[-1]
    assert stored.id == comment_id
    assert stored.body == f"Looks like a regression.\n\n{MARKER}"


def test_add_comment_round_trips_unicode_and_newlines(reg: ToolRegistry, mock: MockJira) -> None:
    body = "café \U0001f600 line one\nline two\n\nsecond paragraph"
    reg.execute(prepare(reg, "add_comment", key="WEB-1", body=body), IDEM)
    assert mock.issues["WEB-1"].comments[-1].body == f"{body}\n\n{MARKER}"


def test_add_comment_body_length_is_bounded(reg: ToolRegistry) -> None:
    with pytest.raises(PrepareError):
        prepare(reg, "add_comment", key="WEB-1", body="")
    with pytest.raises(PrepareError):
        prepare(reg, "add_comment", key="WEB-1", body="x" * 5001)


# -- transition_issue -------------------------------------------------------------------------


@pytest.mark.parametrize("spelling", ["done", "DONE", "Done"])
def test_transition_matches_the_target_status_in_any_case(
    reg: ToolRegistry, mock: MockJira, spelling: str
) -> None:
    key = todo_key(mock)
    reg.execute(prepare(reg, "transition_issue", key=key, to_status=spelling), IDEM)
    assert mock.issues[key].status == "Done"


def test_transition_to_an_unknown_status_is_refused(reg: ToolRegistry, mock: MockJira) -> None:
    key = todo_key(mock)
    action = prepare(reg, "transition_issue", key=key, to_status="Blocked")
    with pytest.raises(ActionRefused) as info:
        reg.execute(action, IDEM)
    assert info.value.reason == "no transition from 'To Do' to 'Blocked'"
    assert ours(mock) == []


# -- assign_issue -----------------------------------------------------------------------------


def test_assign_sets_the_account_id_and_can_unassign(reg: ToolRegistry, mock: MockJira) -> None:
    reg.execute(prepare(reg, "assign_issue", key="WEB-2", assignee="lee"), IDEM)
    assert mock.issues["WEB-2"].assignee == "acc-lee"
    reg.execute(prepare(reg, "assign_issue", key="WEB-2", assignee=None), "other-key-0000")
    assert mock.issues["WEB-2"].assignee is None


def test_assign_to_an_unknown_user_is_refused_at_prepare(reg: ToolRegistry, mock: MockJira) -> None:
    with pytest.raises(PrepareError):
        prepare(reg, "assign_issue", key="WEB-2", assignee="zoe")
    assert mock.writes == []


# -- link_issues ------------------------------------------------------------------------------


def test_link_issues_creates_the_link(reg: ToolRegistry, mock: MockJira) -> None:
    action = prepare(reg, "link_issues", from_key="WEB-1", to_key="WEB-2", link_type="Blocks")
    assert action.target_ref == "issue:WEB-1"
    reg.execute(action, IDEM)
    assert ("Blocks", "outward", "WEB-2") in mock.issues["WEB-1"].links
    assert ("Blocks", "inward", "WEB-1") in mock.issues["WEB-2"].links


# -- faults on the write -----------------------------------------------------------------------

_FAULT_CALLS: list[tuple[str, dict[str, Any], str, str]] = [
    (
        "create_issue",
        {"project": "WEB", "issue_type": "Task", "summary": "s"},
        "POST",
        r"/rest/api/3/issue",
    ),
    ("update_fields", {"key": "WEB-1", "priority": "Low"}, "PUT", r"/rest/api/3/issue/WEB-1"),
    ("add_comment", {"key": "WEB-1", "body": "b"}, "POST", r"/rest/api/3/issue/WEB-1/comment"),
    (
        "transition_issue",
        {"key": "WEB-3", "to_status": "Done"},
        "POST",
        r"/rest/api/3/issue/WEB-3/transitions",
    ),
    (
        "assign_issue",
        {"key": "WEB-2", "assignee": "lee"},
        "PUT",
        r"/rest/api/3/issue/WEB-2/assignee",
    ),
    (
        "link_issues",
        {"from_key": "WEB-1", "to_key": "WEB-2", "link_type": "Relates"},
        "POST",
        r"/rest/api/3/issueLink",
    ),
]


@pytest.mark.parametrize("kind", ["error_500", "rate_limit_429", "commit_then_timeout"])
@pytest.mark.parametrize(("tool", "args", "method", "path"), _FAULT_CALLS)
def test_every_write_fault_is_outcome_unknown(
    reg: ToolRegistry,
    mock: MockJira,
    tool: str,
    args: dict[str, Any],
    method: str,
    path: str,
    kind: str,
) -> None:
    action = prepare(reg, tool, **args)
    mock.faults.add(Fault(kind, method, path))  # type: ignore[arg-type]
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert len(ours(mock)) == 1


def test_a_failed_pre_write_read_is_outcome_unknown_and_sends_no_write(
    reg: ToolRegistry, mock: MockJira
) -> None:
    action = prepare(reg, "update_fields", key="WEB-1", priority="Low")
    mock.faults.add(Fault("error_500", "GET", r"/rest/api/3/issue/WEB-1", times=3))
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, IDEM)
    assert mock.writes == []


def test_a_definite_rejection_is_a_refusal(reg: ToolRegistry, mock: MockJira) -> None:
    action = prepare(reg, "update_fields", key="WEB-1", priority="Low")
    del mock.issues["WEB-1"]
    with pytest.raises(ActionRefused):
        reg.execute(action, IDEM)


def test_pre_write_reads_that_ate_the_budget_stop_before_the_write(
    reg: ToolRegistry, mock: MockJira, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = prepare(reg, "update_fields", key="WEB-1", priority="Low")
    ticks = iter([0.0, 12.0, 12.0, 12.0])
    monkeypatch.setattr(writes, "_now", lambda: next(ticks))
    with pytest.raises(ActionRefused, match="nothing was sent"):
        reg.execute(action, IDEM)
    assert mock.writes == []


def test_execute_guards_through_the_gateway(
    mock: MockJira, client: JiraClient, gw: JiraGateway, cfg: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    original = gw.guard_write

    def spy(key: str) -> Any:
        seen.append(key)
        return original(key)

    monkeypatch.setattr(gw, "guard_write", spy)
    reg = build_registry(gw)
    reg.execute(prepare(reg, "add_comment", key="WEB-1", body="hi"), IDEM)
    assert seen == ["WEB-1"]


# -- target binding ---------------------------------------------------------------------------


def _retarget(action: Action, **changes: JSON) -> Action:
    return dataclasses.replace(action, args={**action.args, **changes})


@pytest.mark.parametrize(
    ("tool", "args", "field", "other"),
    [
        ("update_fields", {"key": "WEB-1", "priority": "Low"}, "key", "WEB-2"),
        ("add_comment", {"key": "WEB-1", "body": "b"}, "key", "WEB-2"),
        ("transition_issue", {"key": "WEB-3", "to_status": "Done"}, "key", "WEB-2"),
        ("assign_issue", {"key": "WEB-2", "assignee": "lee"}, "key", "WEB-1"),
        (
            "link_issues",
            {"from_key": "WEB-1", "to_key": "WEB-2", "link_type": "Relates"},
            "from_key",
            "WEB-3",
        ),
        (
            "create_issue",
            {"project": "WEB", "issue_type": "Task", "summary": "s"},
            "project",
            "API",
        ),
    ],
)
def test_execute_and_reconcile_refuse_args_that_name_another_target(
    reg: ToolRegistry,
    mock: MockJira,
    tool: str,
    args: dict[str, Any],
    field: str,
    other: str,
) -> None:
    action = _retarget(prepare(reg, tool, **args), **{field: other})
    with pytest.raises(ActionRefused, match="args do not match the approved target"):
        reg.execute(action, IDEM)
    with pytest.raises(ActionRefused, match="args do not match the approved target"):
        reg.reconcile(action, IDEM, 100_000)
    assert mock.writes == []


# -- fix round 1 ------------------------------------------------------------------------------


def test_label_update_survives_a_confidential_label_added_just_before_the_put(
    reg: ToolRegistry, mock: MockJira, clock: Clock
) -> None:
    action = prepare(reg, "update_fields", key="WEB-2", labels_add=["urgent"], priority="Low")
    clock.advance(1_000)
    # The teammate's edit lands after our guard read and before our PUT is handled.
    mock.faults.add(
        Fault(
            "concurrent_edit",
            "PUT",
            r"/rest/api/3/issue/WEB-2",
            edit={"labels_add": ["confidential"]},
        )
    )
    reg.execute(action, IDEM)
    labels = mock.issues["WEB-2"].labels
    assert "confidential" in labels
    assert "urgent" in labels
    body = ours(mock)[0].body
    assert body == {
        "fields": {"priority": {"name": "Low"}},
        "update": {"labels": [{"add": "urgent"}]},
    }


def test_update_rejects_a_label_in_both_add_and_remove(reg: ToolRegistry) -> None:
    with pytest.raises(PrepareError, match="both"):
        prepare(reg, "update_fields", key="WEB-1", labels_add=["a"], labels_remove=["a"])


def test_edited_plans_cannot_smuggle_reserved_labels_past_execute(
    reg: ToolRegistry, mock: MockJira
) -> None:
    create = _retarget(
        prepare(reg, "create_issue", project="WEB", issue_type="Task", summary="s"),
        labels=["lk-forged"],
    )
    with pytest.raises(ActionRefused, match="reserved"):
        reg.execute(create, IDEM)
    update = _retarget(
        prepare(reg, "update_fields", key="WEB-1", priority="Low"),
        labels_remove=["lk-abc"],
    )
    with pytest.raises(ActionRefused, match="reserved"):
        reg.execute(update, IDEM)
    assert ours(mock) == []


def test_add_comment_skips_the_post_when_its_marker_already_exists(
    reg: ToolRegistry, mock: MockJira, gw: JiraGateway
) -> None:
    action = prepare(reg, "add_comment", key="WEB-1", body="a note")
    existing = gw.add_comment("WEB-1", f"a note\n\n{MARKER}")  # an earlier attempt landed
    posted = len(mock.issues["WEB-1"].comments)
    writes_before = len(mock.writes)
    assert reg.execute(action, IDEM) == existing
    assert len(mock.issues["WEB-1"].comments) == posted
    assert len(mock.writes) == writes_before


@pytest.mark.parametrize("to_key", ["web 1", "WEB-1", "../x"])
def test_link_execute_refuses_a_bad_or_self_to_key(
    reg: ToolRegistry, mock: MockJira, to_key: str
) -> None:
    action = _retarget(
        prepare(reg, "link_issues", from_key="WEB-1", to_key="WEB-2", link_type="Relates"),
        to_key=to_key,
    )
    with pytest.raises(ActionRefused):
        reg.execute(action, IDEM)
    assert mock.writes == []


def test_jira_error_text_is_wrapped_in_a_data_block(reg: ToolRegistry, mock: MockJira) -> None:
    action = _retarget(
        prepare(reg, "update_fields", key="WEB-1", priority="Low"), priority="Urgent"
    )
    with pytest.raises(ActionRefused) as info:
        reg.execute(action, IDEM)
    assert "<jira_data>" in info.value.reason
    assert info.value.reason.endswith("</jira_data>")
    with pytest.raises(PrepareError, match="<jira_data>"):
        prepare(reg, "update_fields", key="WEB-9999", priority="Low")


def test_writes_go_through_the_write_client(
    mock: MockJira, clock: Clock, cfg: Any, make_client: Any
) -> None:
    from conftest import BASE_FIXTURE
    from lockkeeper.mockjira.fixtures import load_fixture

    other = MockJira(clock)
    other.load(load_fixture(BASE_FIXTURE))
    gw = JiraGateway(make_client(mock), cfg, write_client=make_client(other))
    reg = build_registry(gw)
    action = prepare(reg, "update_fields", key="WEB-1", priority="Lowest")
    # the write-side mock is a copy with the same versions
    reg.execute(action, IDEM)
    assert mock.writes == []
    assert [w.applied for w in other.writes] == [True]
