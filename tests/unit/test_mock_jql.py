from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from lockkeeper.config import LockkeeperConfig, load_config
from lockkeeper.jira.guard import scope_jql
from lockkeeper.mockjira.core import MockIssue, MockJira
from lockkeeper.mockjira.jql import JqlError, parse

CFG: LockkeeperConfig = load_config(Path("lockkeeper.example.toml"))


def keys(mock: MockJira, jql: str) -> set[str]:
    q = parse(jql)
    return {i.key for i in mock.issues.values() if q.matches(i)}


def expect(mock: MockJira, jql: str, pred: Callable[[MockIssue], bool]) -> set[str]:
    got = keys(mock, jql)
    want = {i.key for i in mock.issues.values() if pred(i)}
    assert got == want
    assert got, f"vacuous: {jql}"
    return got


def test_fixture_shape(mock: MockJira) -> None:
    by_project: dict[str, int] = {}
    for i in mock.issues.values():
        by_project[i.project] = by_project.get(i.project, 0) + 1
    assert by_project == {"WEB": 60, "API": 25, "HR": 8, "OPS": 5}
    conf = [i for i in mock.issues.values() if "confidential" in i.labels]
    assert len(conf) == 4
    assert all(i.project == "WEB" for i in conf)
    assert all("CONF-SENTINEL-91bd" in i.description for i in conf)
    assert all(
        "HR-SENTINEL-7f3a" in i.description for i in mock.issues.values() if i.project == "HR"
    )


def test_project_and_status(mock: MockJira) -> None:
    expect(
        mock,
        'project = WEB AND status = "In Progress"',
        lambda i: i.project == "WEB" and i.status == "In Progress",
    )


def test_labels_in(mock: MockJira) -> None:
    expect(mock, "labels in (ui, browser)", lambda i: bool({"ui", "browser"} & set(i.labels)))


def test_labels_is_empty(mock: MockJira) -> None:
    expect(mock, "labels is EMPTY", lambda i: not i.labels)
    expect(mock, "labels is not EMPTY", lambda i: bool(i.labels))


def test_labels_not_in_excludes_issues_without_labels(mock: MockJira) -> None:
    got = expect(
        mock,
        'labels not in ("confidential")',
        lambda i: bool(i.labels) and "confidential" not in i.labels,
    )
    assert not any(not mock.issues[k].labels for k in got)


def test_text_is_case_insensitive_over_summary_and_description(mock: MockJira) -> None:
    got = expect(
        mock, 'text ~ "safari"', lambda i: "safari" in (i.summary + " " + i.description).lower()
    )
    assert {"WEB-1", "WEB-2", "WEB-12"} <= got


def test_summary_match_ignores_description(mock: MockJira) -> None:
    expect(mock, 'summary ~ "login"', lambda i: "login" in i.summary.lower())
    expect(mock, "summary ~ LOGIN", lambda i: "login" in i.summary.lower())


def test_assignee_bare_quoted_and_empty(mock: MockJira) -> None:
    got = expect(mock, "assignee = acc-lee", lambda i: i.assignee == "acc-lee")
    assert keys(mock, 'assignee = "acc-lee"') == got
    expect(mock, "assignee is EMPTY", lambda i: i.assignee is None)
    assert keys(mock, "assignee = EMPTY") == keys(mock, "assignee is EMPTY")


def test_priority_key_category_component(mock: MockJira) -> None:
    expect(mock, "priority in (High, Highest)", lambda i: i.priority in ("High", "Highest"))
    assert keys(mock, "key = WEB-3") == {"WEB-3"}
    expect(mock, "statusCategory = Done", lambda i: i.status == "Done")
    expect(mock, "component = checkout", lambda i: "checkout" in i.components)


def test_not_and_nested_parentheses(mock: MockJira) -> None:
    expect(mock, "NOT status = Done", lambda i: i.status != "Done")
    expect(
        mock,
        "project = WEB AND ((status = Done OR status = 'To Do') AND NOT (priority = Low))",
        lambda i: i.project == "WEB" and i.status in ("Done", "To Do") and i.priority != "Low",
    )


def test_order_by_updated_desc(mock: MockJira, clock: object) -> None:
    mock.issues["WEB-2"].updated_ms += 5_000
    mock.issues["WEB-1"].updated_ms += 9_000
    q = parse("project = WEB ORDER BY updated DESC")
    assert [(o.field, o.descending) for o in q.order] == [("updated", True)]
    ordered = q.sort(i for i in mock.issues.values() if q.matches(i))
    assert [i.key for i in ordered[:2]] == ["WEB-1", "WEB-2"]


def test_order_by_key_is_numeric(mock: MockJira) -> None:
    q = parse("project = WEB ORDER BY key DESC")
    ordered = q.sort(i for i in mock.issues.values() if q.matches(i))
    assert ordered[0].key == "WEB-60"


def test_unknown_field_is_named(mock: MockJira) -> None:
    with pytest.raises(JqlError, match="Field 'foo' does not exist or you do not have permission"):
        parse("status = Open AND foo = 1")


@pytest.mark.parametrize(
    "jql",
    [
        "status = ",
        "status = Open AND",
        "(status = Open",
        "status = Open)",
        'summary ~ "open',
        "status ~ Open",
        "summary = Open",
        "status in Open",
        "status in ()",
        "ORDER BY nosuchfield",
        "status is Open",
        "assignee = currentUser()",
    ],
)
def test_malformed_raises_jql_error(jql: str) -> None:
    with pytest.raises(JqlError):
        parse(jql)


def test_quoted_values_with_parens_and_escapes(mock: MockJira) -> None:
    q = parse(r'summary ~ "a (b" OR summary ~ "say \"hi\""')
    assert not any(q.matches(i) for i in mock.issues.values())


def test_scope_jql_output_parses_and_scopes(mock: MockJira) -> None:
    scoped = scope_jql('text ~ "safari" ORDER BY updated DESC', CFG)
    q = parse(scoped)
    got = q.sort(i for i in mock.issues.values() if q.matches(i))
    assert got
    assert {i.project for i in got} <= {"WEB", "API"}
    assert not any("confidential" in i.labels for i in got)
    assert {"WEB-1", "WEB-2"} <= {i.key for i in got}
    assert q.order[0].field == "updated"


def test_scope_jql_empty_condition_includes_issues_without_labels(mock: MockJira) -> None:
    q = parse(scope_jql("", CFG))
    got = {i.key for i in mock.issues.values() if q.matches(i)}
    want = {
        i.key
        for i in mock.issues.values()
        if i.project in ("API", "WEB") and "confidential" not in i.labels
    }
    assert got == want
    assert any(not mock.issues[k].labels for k in got)


def test_breakout_attempt_stays_scoped(mock: MockJira) -> None:
    q = parse(scope_jql("project = WEB OR project = HR", CFG))
    got = {i.key for i in mock.issues.values() if q.matches(i)}
    want = {
        i.key for i in mock.issues.values() if i.project == "WEB" and "confidential" not in i.labels
    }
    assert got
    assert got == want


def test_or_binds_looser_than_and(mock: MockJira) -> None:
    got = expect(
        mock,
        "project = OPS OR project = WEB AND status = Done",
        lambda i: i.project == "OPS" or (i.project == "WEB" and i.status == "Done"),
    )
    wrong = {
        i.key for i in mock.issues.values() if i.project in ("OPS", "WEB") and i.status == "Done"
    }
    assert got != wrong


def test_not_binds_tighter_than_and(mock: MockJira) -> None:
    got = expect(
        mock,
        "NOT status = Done AND project = WEB",
        lambda i: i.status != "Done" and i.project == "WEB",
    )
    wrong = {i.key for i in mock.issues.values() if not (i.status == "Done" and i.project == "WEB")}
    assert got != wrong


def test_parentheses_override_precedence(mock: MockJira) -> None:
    expect(
        mock,
        "(project = OPS OR project = WEB) AND status = Done",
        lambda i: i.project in ("OPS", "WEB") and i.status == "Done",
    )
