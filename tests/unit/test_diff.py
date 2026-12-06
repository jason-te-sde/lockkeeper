from __future__ import annotations

from sluice.core.model import Action

from lockkeeper.config import LockkeeperConfig
from lockkeeper.diff import FieldDiff, action_diff
from lockkeeper.jira.model import Issue


def issue(**over: object) -> Issue:
    base: dict[str, object] = {
        "key": "WEB-1",
        "project": "WEB",
        "issuetype": "Bug",
        "summary": "s",
        "description": "",
        "status": "To Do",
        "status_category": "new",
        "priority": "Medium",
        "labels": ("ui", "browser"),
        "components": ("login",),
        "duedate": None,
        "assignee": "acc-sam",
        "reporter": "acc-lee",
        "updated": "v1",
        "links": (),
    }
    base.update(over)
    return Issue(**base)  # type: ignore[arg-type]


def act(tool: str, args: dict[str, object], ref: str | None = "issue:WEB-1") -> Action:
    return Action("c1", tool, args, ref, "v1")  # type: ignore[arg-type]


def test_create_lists_every_set_field_with_no_before(cfg: LockkeeperConfig) -> None:
    action = act(
        "create_issue",
        {
            "project": "WEB",
            "issue_type": "Bug",
            "summary": "Broken",
            "description": "Details",
            "priority": "High",
            "labels": ["ui"],
            "components": [],
        },
        "project:WEB",
    )
    diff = action_diff(action, None, cfg)
    by_field = {d.field: d for d in diff}
    assert all(d.before is None for d in diff)
    assert by_field["project"].after == "WEB"
    assert by_field["summary"].after == "Broken"
    assert by_field["priority"].after == "High"
    assert by_field["labels"].after == "ui"
    assert "components" not in by_field


def test_update_fields_shows_only_what_changes(cfg: LockkeeperConfig) -> None:
    action = act(
        "update_fields",
        {
            "key": "WEB-1",
            "priority": "Medium",
            "labels_add": ["new", "ui"],
            "labels_remove": ["browser"],
            "duedate": "2026-12-31",
        },
    )
    diff = action_diff(action, issue(), cfg)
    assert diff == [
        FieldDiff("labels", "browser, ui", "new, ui"),
        FieldDiff("duedate", None, "2026-12-31"),
    ]


def test_update_fields_components_and_priority(cfg: LockkeeperConfig) -> None:
    action = act("update_fields", {"key": "WEB-1", "priority": "High", "components": ["cart"]})
    diff = action_diff(action, issue(), cfg)
    assert diff == [
        FieldDiff("priority", "Medium", "High"),
        FieldDiff("components", "login", "cart"),
    ]


def test_update_fields_without_a_current_issue_has_no_before(cfg: LockkeeperConfig) -> None:
    diff = action_diff(act("update_fields", {"key": "WEB-1", "priority": "Low"}), None, cfg)
    assert diff == [FieldDiff("priority", None, "Low")]


def test_transition_shows_the_status(cfg: LockkeeperConfig) -> None:
    diff = action_diff(act("transition_issue", {"key": "WEB-1", "to_status": "Done"}), issue(), cfg)
    assert diff == [FieldDiff("status", "To Do", "Done")]


def test_assign_shows_usernames(cfg: LockkeeperConfig) -> None:
    diff = action_diff(act("assign_issue", {"key": "WEB-1", "assignee": "lee"}), issue(), cfg)
    assert diff == [FieldDiff("assignee", "sam", "lee")]
    nobody = action_diff(act("assign_issue", {"key": "WEB-1", "assignee": None}), issue(), cfg)
    assert nobody == [FieldDiff("assignee", "sam", None)]


def test_comment_shows_the_body(cfg: LockkeeperConfig) -> None:
    diff = action_diff(act("add_comment", {"key": "WEB-1", "body": "Looks fixed"}), issue(), cfg)
    assert diff == [FieldDiff("comment", None, "Looks fixed")]


def test_link_shows_type_and_target(cfg: LockkeeperConfig) -> None:
    args: dict[str, object] = {"from_key": "WEB-1", "to_key": "API-2", "link_type": "Blocks"}
    assert action_diff(act("link_issues", args), issue(), cfg) == [
        FieldDiff("link", None, "Blocks API-2")
    ]
