from __future__ import annotations

import re

import pytest

from conftest import Clock
from lockkeeper.jira.client import JiraBadRequest, JiraClient, JiraNotFound
from lockkeeper.mockjira.core import MockJira

FIELDS = ["summary", "status", "labels", "updated", "assignee", "priority", "components"]
ISO_MS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+0000$")


def test_get_issue_returns_every_parsed_field(client: JiraClient) -> None:
    i = client.get_issue("WEB-1")
    assert (i.key, i.project) == ("WEB-1", "WEB")
    assert all([i.summary, i.description, i.status, i.status_category])
    assert all([i.issuetype, i.priority, i.reporter])
    assert ISO_MS.match(i.updated)


def test_get_issue_fields_subset_and_missing(client: JiraClient) -> None:
    i = client.get_issue("WEB-1", fields=["summary"])
    assert i.summary
    assert (i.status, i.labels) == ("", ())
    with pytest.raises(JiraNotFound):
        client.get_issue("WEB-999")


def test_search_pages_with_tokens_and_fields(client: JiraClient) -> None:
    got = client.search("project = WEB ORDER BY key ASC", fields=FIELDS, limit=250)
    assert len(got) == 60
    assert [i.key for i in got[:3]] == ["WEB-1", "WEB-2", "WEB-3"]
    small = client.search("project = WEB ORDER BY key ASC", fields=["summary"], limit=7)
    assert [i.key for i in small] == [f"WEB-{n}" for n in range(1, 8)]


def test_search_bad_jql_and_unbounded(client: JiraClient) -> None:
    with pytest.raises(JiraBadRequest, match="foo"):
        client.search("foo = 1", fields=["summary"])
    with pytest.raises(JiraBadRequest):
        client.search("ORDER BY created", fields=["summary"])


def test_create_issue_sets_state_and_lag(mock: MockJira, client: JiraClient, clock: Clock) -> None:
    key = client.create_issue(
        {
            "project": {"key": "WEB"},
            "issuetype": {"name": "Task"},
            "summary": "Fresh ticket",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "body"}]}],
            },
            "labels": ["lk-abc"],
        }
    )
    assert key == "WEB-61"
    issue = client.get_issue(key)
    assert (issue.summary, issue.description, issue.labels) == ("Fresh ticket", "body", ("lk-abc",))
    assert (issue.status, issue.priority) == ("To Do", "Medium")
    assert client.search('labels = "lk-abc"', fields=["summary"]) == []
    clock.advance(mock.index_lag_ms - 1)
    assert client.search('labels = "lk-abc"', fields=["summary"]) == []
    clock.advance(1)
    assert [i.key for i in client.search('labels = "lk-abc"', fields=["summary"])] == [key]


def test_create_validation_errors(client: JiraClient) -> None:
    with pytest.raises(JiraBadRequest, match="summary"):
        client.create_issue({"project": {"key": "WEB"}, "issuetype": {"name": "Task"}})
    with pytest.raises(JiraBadRequest, match="issuetype"):
        client.create_issue(
            {"project": {"key": "WEB"}, "issuetype": {"name": "Nope"}, "summary": "x"}
        )
    with pytest.raises(JiraBadRequest, match="zzz"):
        client.create_issue(
            {"project": {"key": "WEB"}, "issuetype": {"name": "Task"}, "summary": "x", "zzz": 1}
        )


def test_edit_issue_edits_are_visible_to_search_at_once(
    mock: MockJira, client: JiraClient, clock: Clock
) -> None:
    before = mock.issues["WEB-5"].updated
    clock.advance(1_000)
    client.edit_issue(
        "WEB-5",
        {
            "priority": {"name": "Highest"},
            "labels": ["zed"],
            "components": [{"name": "newcomp"}],
            "duedate": "2027-01-02",
        },
    )
    i = client.get_issue("WEB-5")
    assert (i.priority, i.labels, i.components, i.duedate) == (
        "Highest",
        ("zed",),
        ("newcomp",),
        "2027-01-02",
    )
    assert i.updated != before
    assert [x.key for x in client.search("labels = zed", fields=["summary"])] == ["WEB-5"]
    assert (mock.writes[-1].applied, mock.writes[-1].issue_key) == (True, "WEB-5")


def test_edit_validation(client: JiraClient) -> None:
    with pytest.raises(JiraBadRequest):
        client.edit_issue("WEB-5", {"priority": {"name": "Urgent"}})
    with pytest.raises(JiraBadRequest):
        client.edit_issue("WEB-5", {"labels": ["has space"]})
    with pytest.raises(JiraNotFound):
        client.edit_issue("WEB-999", {"summary": "x"})


def test_comments_roundtrip_and_paging(mock: MockJira, client: JiraClient, clock: Clock) -> None:
    ids = []
    for n in range(3):
        clock.advance(10)
        ids.append(client.add_comment("WEB-2", f"first {n}\n\n[lockkeeper:lk-abc]"))
    got = client.comments("WEB-2")
    assert [c.id for c in got] == ids
    assert len(set(ids)) == 3
    assert got[0].body == "first 0\n\n[lockkeeper:lk-abc]"
    assert got[0].author == "acc-lockkeeper"
    assert ISO_MS.match(got[0].created)
    assert got[0].created != got[2].created
    assert client.comments("WEB-1") == []
    with pytest.raises(JiraNotFound):
        client.comments("WEB-999")


def test_transitions_follow_the_workflow(mock: MockJira, client: JiraClient) -> None:
    mock.issues["WEB-1"].status = "To Do"
    names = {t.name: t for t in client.transitions("WEB-1")}
    assert {t.to_status for t in names.values()} == {"In Progress", "Done"}
    done = next(t for t in names.values() if t.to_status == "Done")
    assert done.to_category == "done"
    client.transition("WEB-1", done.id)
    i = client.get_issue("WEB-1")
    assert (i.status, i.status_category) == ("Done", "done")
    assert client.transitions("WEB-1") == []
    with pytest.raises(JiraBadRequest):
        client.transition("WEB-1", "11")


def test_in_progress_can_go_back(mock: MockJira, client: JiraClient) -> None:
    mock.issues["WEB-3"].status = "In Progress"
    mock.issues["WEB-3"].status_category = "indeterminate"
    to = {t.to_status for t in client.transitions("WEB-3")}
    assert to == {"To Do", "Done"}


def test_assign_and_unassign(mock: MockJira, client: JiraClient) -> None:
    client.assign("WEB-4", "acc-omar")
    assert client.get_issue("WEB-4").assignee == "acc-omar"
    client.assign("WEB-4", None)
    assert client.get_issue("WEB-4").assignee is None
    with pytest.raises(JiraBadRequest):
        client.assign("WEB-4", "acc-nobody")
    assert [w.applied for w in mock.writes] == [True, True, False]


def test_link_roles_follow_the_notes(mock: MockJira, client: JiraClient) -> None:
    client.link("Blocks", "WEB-1", "WEB-2")
    a = client.get_issue("WEB-1")
    b = client.get_issue("WEB-2")
    assert [(link.type, link.direction, link.other_key) for link in a.links] == [
        ("Blocks", "outward", "WEB-2")
    ]
    assert [(link.type, link.direction, link.other_key) for link in b.links] == [
        ("Blocks", "inward", "WEB-1")
    ]
    with pytest.raises(JiraNotFound):
        client.link("NoSuchType", "WEB-1", "WEB-2")
    with pytest.raises(JiraNotFound):
        client.link("Blocks", "WEB-1", "WEB-999")


def test_updated_changes_on_every_write_even_with_a_frozen_clock(
    mock: MockJira, client: JiraClient
) -> None:
    seen = [client.get_issue("WEB-6").updated]
    client.edit_issue("WEB-6", {"summary": "a"})
    seen.append(client.get_issue("WEB-6").updated)
    client.add_comment("WEB-6", "c")
    seen.append(client.get_issue("WEB-6").updated)
    client.assign("WEB-6", "acc-sam")
    seen.append(client.get_issue("WEB-6").updated)
    client.link("Relates", "WEB-6", "WEB-7")
    seen.append(client.get_issue("WEB-6").updated)
    assert len(set(seen)) == 5
    assert all(ISO_MS.match(s) for s in seen)


def test_updated_is_built_from_the_clock(mock: MockJira, client: JiraClient, clock: Clock) -> None:
    clock.now = 1_796_465_730_123 + 3_600_000
    client.edit_issue("WEB-6", {"summary": "a"})
    assert client.get_issue("WEB-6").updated == "2026-12-05T11:15:30.123+0000"


def test_auth_header_is_tolerated_and_unknown_route_is_404(mock: MockJira) -> None:
    resp = mock.handle("GET", "/rest/api/3/nothing", {}, None)
    assert resp.status == 404
    assert resp.body == {
        "errorMessages": ["Not found: GET /rest/api/3/nothing"],
        "errors": {},
        "status": 404,
    }


def test_snapshot_is_json_and_stable_under_reads(mock: MockJira, client: JiraClient) -> None:
    snap = mock.snapshot()
    client.get_issue("WEB-1")
    client.search("project = WEB", fields=["summary"])
    assert mock.snapshot() == snap
    client.edit_issue("WEB-1", {"summary": "different"})
    assert mock.snapshot() != snap


def test_edit_update_labels_add_and_remove_keep_other_labels(
    mock: MockJira, client: JiraClient
) -> None:
    mock.issues["WEB-5"].labels[:] = ["keep", "drop"]
    client.edit_issue(
        "WEB-5", {}, {"labels": [{"add": "new"}, {"remove": "drop"}, {"add": "keep"}]}
    )
    assert client.get_issue("WEB-5").labels == ("keep", "new")
    assert mock.writes[-1].applied


def test_edit_update_rejects_unsupported_operations(client: JiraClient) -> None:
    for bad in (
        {"labels": [{"set": ["x"]}]},
        {"labels": [{"add": "has space"}]},
        {"labels": [{"add": "a", "remove": "b"}]},
        {"summary": [{"set": "x"}]},
    ):
        with pytest.raises(JiraBadRequest):
            client.edit_issue("WEB-5", {}, bad)  # type: ignore[arg-type]
