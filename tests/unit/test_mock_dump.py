from __future__ import annotations

import json

from conftest import BASE_FIXTURE, Clock
from lockkeeper.jira.model import JSON
from lockkeeper.mockjira.core import MockJira
from lockkeeper.mockjira.faults import Fault
from lockkeeper.mockjira.fixtures import load_fixture, with_load_issues

CREATE: dict[str, JSON] = {
    "fields": {
        "project": {"key": "WEB"},
        "issuetype": {"name": "Task"},
        "summary": "Round trip",
        "labels": ["a"],
    }
}


def test_dump_restore_round_trips(mock: MockJira, clock: Clock) -> None:
    mock.handle("POST", "/rest/api/3/issue", {}, CREATE)
    mock.handle(
        "POST",
        "/rest/api/3/issue/WEB-1/comment",
        {},
        {"body": {"type": "doc", "version": 1, "content": []}},
    )
    mock.handle("PUT", "/rest/api/3/issue/WEB-2", {}, {"fields": {"priority": {"name": "High"}}})
    link: dict[str, JSON] = {
        "type": {"name": "Duplicate"},
        "inwardIssue": {"key": "WEB-1"},
        "outwardIssue": {"key": "WEB-2"},
    }
    mock.handle("POST", "/rest/api/3/issueLink", {}, link)
    mock.faults.add(Fault("error_500", "POST", r"/rest/api/3/issue"))
    mock.handle("POST", "/rest/api/3/issue", {}, CREATE)
    assert [w.applied for w in mock.writes] == [True, True, True, True, False]

    dumped = mock.dump()
    json.dumps(dumped)  # the dump must be plain JSON
    restored = MockJira.restore(dumped, clock)
    assert restored.dump() == dumped
    assert restored.snapshot() == mock.snapshot()
    assert restored.writes == mock.writes
    assert restored._transition_defs == mock._transition_defs
    # Counters survive: the next create continues the numbering and the ids.
    again = restored.handle("POST", "/rest/api/3/issue", {}, CREATE)
    expected = mock.handle("POST", "/rest/api/3/issue", {}, CREATE)
    assert again.body == expected.body


def test_with_load_issues_adds_the_project_and_numbered_issues(clock: Clock) -> None:
    fixture = with_load_issues(load_fixture(BASE_FIXTURE), 3)
    m = MockJira(clock)
    m.load(fixture)
    assert "LOAD" in m._projects
    assert {k for k in m.issues if k.startswith("LOAD-")} == {"LOAD-1", "LOAD-2", "LOAD-3"}
    assert m.issues["LOAD-2"].summary == "load seed 2"
    assert m.issues["LOAD-2"].status == "To Do"
    assert m.issues["LOAD-2"].priority == "Medium"
    resp = m.handle("GET", "/rest/api/3/search/jql", {"jql": "project = LOAD"}, None)
    assert isinstance(resp.body, dict)
    assert len(resp.body["issues"]) == 3  # type: ignore[arg-type]
    # The input fixture is not modified, and an existing LOAD project is not duplicated.
    original = load_fixture(BASE_FIXTURE)
    assert "LOAD" not in json.dumps(original["projects"])
    twice = with_load_issues(fixture, 1)
    assert json.dumps(twice["projects"]).count('"LOAD"') == 1
